"""
Раздел «Счета» (invoices). Phase 1: создание, управление, архив.
Оплата (on-chain) — Phase 2.

Создатель публикует счёт, плательщики платят ему напрямую. UI построен по
аналогии с чеками. Callback-префикс `inv:`.
"""

from __future__ import annotations

import html
import logging
from decimal import Decimal, InvalidOperation

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from app.bot import pending_state
from app.bot.panel import ack
from app.bot.panel import push_text_panel
from app.db.models import AccountType
from app.db.session import SessionLocal
from app.localization import t
from app.i18n import display_ticker, fmt_amount
from app.services import invoice_service as inv_svc
from app.services.keyed_lock import keyed_lock
from app.services.ledger_service import LedgerService
from app.services.security import SecretCipher

log = logging.getLogger(__name__)
router = Router(name="invoices")
_ledger = LedgerService()
_cipher = SecretCipher()

# Минимум GRAM/TON на газ нативного перевода. Если GRAM на кошельке меньше —
# им нельзя оплатить (нечем платить газ), поэтому GRAM не предлагаем в выборе.
# Жетоны (USDT/…) газа не требуют — у них gasless-relay, остаются доступны.
_TON_GAS_MIN = Decimal("0.02")

# Состояние оплаты: uid → {slug, invoice_id, wallet_id, currency, meta, amount,
#   anon, comment, usd}
_pay: dict[int, dict] = {}
_pending_pay_amount: set[int] = set()
_pending_pay_comment: set[int] = set()

# Состояние создания: uid → {kind, selected:[dict], accept_any, page, mode, invoice_id}
_draft: dict[int, dict] = {}
# Ожидаемый текстовый ввод: uid → (field, invoice_id|0). field ∈
#   add_currency | close_amount | min_amount | description | reward
_pending: dict[int, tuple[str, int]] = {}
_pending_media: dict[int, int] = {}  # uid → invoice_id (ждём фото/гиф)

_BASE_CURRENCIES = ["USDT", "TON"]
_PER_PAGE = 15


def _set_pending(uid: int, field: str, invoice_id: int = 0) -> None:
    _pending_media.pop(uid, None)
    _pending[uid] = (field, invoice_id)
    pending_state.mark(uid)


def _clear_pending(uid: int) -> None:
    _pending.pop(uid, None)
    _pending_media.pop(uid, None)


def _cancel_pending(uid: int) -> None:
    """Снять все «жду сообщение» состояния счетов (навигация/команда)."""
    _clear_pending(uid)
    _pending_pay_amount.discard(uid)
    _pending_pay_comment.discard(uid)


pending_state.register_canceler(_cancel_pending)


def _fmt_usd(v: Decimal | None) -> str:
    if v is None:
        return t.INV_NOT_SPECIFIED
    q = fmt_amount(v)
    return f"{q} USD"


# ---------------------------------------------------------------------------
# Главное меню
# ---------------------------------------------------------------------------

async def render_invoices_main(*, bot: Bot, chat_id: int, uid: int, uname: str | None):
    _clear_pending(uid)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        active = await inv_svc.list_active(db, user.id)
        archived = await inv_svc.list_archived(db, user.id)
    me = await bot.me()
    text = t.INV_INTRO.format(me=me.username)
    rows = [[InlineKeyboardButton(text=t.INV_CREATE_BTN, callback_data="inv:create")]]
    if active:
        rows.append([InlineKeyboardButton(
            text=t.INV_ACTIVE_BTN.format(n=len(active)), callback_data="inv:active",
        )])
    if archived:
        rows.append([InlineKeyboardButton(
            text=t.INV_ARCHIVE_BTN.format(n=len(archived)), callback_data="inv:archive",
        )])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data=_back_target())])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


def _back_target() -> str:
    from app.bot.panel import get_current_thread_id
    return "crypto:refresh" if get_current_thread_id() else "menu:root"


# ---------------------------------------------------------------------------
# Создание: тип
# ---------------------------------------------------------------------------

async def _render_pick_type(*, bot, chat_id, uid):
    _draft[uid] = {"selected": [], "accept_any": False, "page": 0, "mode": "new"}
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=t.INV_KIND_SINGLE, callback_data="inv:type:single"),
            InlineKeyboardButton(text=t.INV_KIND_MULTI, callback_data="inv:type:multi"),
        ],
        [InlineKeyboardButton(text=t.BACK, callback_data="inv:open")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_PICK_TYPE,
        reply_markup=kb, parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Выбор валют (общий для создания и редактирования)
# ---------------------------------------------------------------------------

def _selected_syms(d: dict) -> set[str]:
    return {c["symbol"].upper() for c in d.get("selected", [])}


async def _render_currency_select(*, bot, chat_id, uid):
    d = _draft.get(uid)
    if not d:
        await render_invoices_main(bot=bot, chat_id=chat_id, uid=uid, uname=None)
        return
    accept_any = d.get("accept_any", False)
    sel = _selected_syms(d)
    # Список отображаемых валют: базовые + выбранные кастомные.
    customs = [c["symbol"].upper() for c in d.get("selected", [])
               if c["symbol"].upper() not in _BASE_CURRENCIES]
    display = list(dict.fromkeys(_BASE_CURRENCIES + customs))

    page = d.get("page", 0)
    pages = max(1, (len(display) + _PER_PAGE - 1) // _PER_PAGE)
    page = max(0, min(page, pages - 1))
    d["page"] = page
    chunk = display[page * _PER_PAGE:(page + 1) * _PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(chunk), 2):
        row = []
        for sym in chunk[i:i + 2]:
            is_sel = (not accept_any) and (sym in sel)
            row.append(InlineKeyboardButton(
                text=display_ticker(sym), callback_data=f"inv:cur_toggle:{sym}",
                style="success" if is_sel else None,
            ))
        rows.append(row)
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="‹", callback_data=f"inv:cur_page:{page-1}"))
        nav.append(InlineKeyboardButton(text=f"{page+1}/{pages}", callback_data="inv:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="›", callback_data=f"inv:cur_page:{page+1}"))
        rows.append(nav)
    rows.append([
        InlineKeyboardButton(text=t.INV_ADD, callback_data="inv:cur_add"),
        InlineKeyboardButton(
            text=t.INV_ANY, callback_data="inv:cur_any",
            style="success" if accept_any else None,
        ),
    ])
    # «Далее» (создание) либо «Сохранить» (редактирование).
    if d.get("mode") == "edit":
        rows.append([InlineKeyboardButton(text=t.INV_SAVE, callback_data="inv:cur_save")])
        rows.append([InlineKeyboardButton(
            text=t.BACK, callback_data=f"inv:page:{d.get('invoice_id')}")])
    else:
        rows.append([InlineKeyboardButton(text=t.INV_NEXT, callback_data="inv:cur_next")])
        rows.append([InlineKeyboardButton(text=t.BACK, callback_data="inv:create")])

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_PICK_CCY_TITLE,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Создание: суммы
# ---------------------------------------------------------------------------

async def _render_close_amount(*, bot, chat_id, uid):
    _set_pending(uid, "close_amount", 0)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=t.INV_MIN_CLOSE_BTN.format(amt=fmt_amount(inv_svc.MIN_CLOSE_USD)),
            callback_data="inv:close_min")],
        [InlineKeyboardButton(text=t.INV_NO_LIMIT, callback_data="inv:close_nolimit")],
        [InlineKeyboardButton(text=t.BACK, callback_data="inv:cur_back")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_CLOSE_TITLE.format(amt=fmt_amount(inv_svc.MIN_CLOSE_USD)),
        reply_markup=kb, parse_mode="HTML",
    )


async def _render_min_amount(*, bot, chat_id, uid):
    _set_pending(uid, "min_amount", 0)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t.INV_NO_LIMIT, callback_data="inv:min_nolimit")],
        [InlineKeyboardButton(text=t.BACK, callback_data="inv:close_back")],
    ])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_MIN_AMOUNT_TITLE,
        reply_markup=kb, parse_mode="HTML",
    )


async def _finalize_create(*, bot, chat_id, uid, uname):
    d = _draft.get(uid) or {}
    _clear_pending(uid)
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        from app.bot.panel import get_current_thread_id
        inv = await inv_svc.create_invoice(
            db, user=user, kind=d.get("kind", "multi"),
            currencies=d.get("selected", []), accept_any=d.get("accept_any", False),
            close_amount_usd=d.get("close_usd"), min_payment_usd=d.get("min_usd"),
            creator_topic_id=get_current_thread_id(),
        )
        invoice_id = inv.id
    _draft.pop(uid, None)
    await render_invoice_page(
        bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=invoice_id,
    )


# ---------------------------------------------------------------------------
# Страница счёта (управление)
# ---------------------------------------------------------------------------

async def render_invoice_page(*, bot, chat_id, uid, uname, invoice_id, qr_shown=False):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        inv = await inv_svc.get_by_id(db, invoice_id)
        if inv is None or inv.creator_user_id != user.id:
            return
        ccy_label = inv_svc.currencies_label(inv)
    me = await bot.me()
    link = f"https://t.me/{me.username}?start=invoice_{inv.slug}"
    kind_title = t.INV_KIND_MULTI_TITLE if inv.kind == "multi" else t.INV_KIND_SINGLE_TITLE

    perms = []
    if inv.anonymous_allowed:
        perms.append(t.INV_ANONYMOUSLY)
    extra = ""
    if inv.comments_allowed:
        extra = t.INV_AND_COMMENT
    perm_anon = (" " + perms[0]) if perms else ""

    lines = [f"<b>📝 {kind_title}</b>", ""]
    if inv.fixed_amount is not None:
        _ccs = inv_svc.parse_currencies(inv)
        _fsym = _ccs[0]["symbol"] if _ccs else ""
        lines.append(t.INV_AMOUNT_TO_PAY.format(amt=fmt_amount(inv.fixed_amount), sym=display_ticker(_fsym)))
    else:
        lines.append(t.INV_CLOSE_AMOUNT_LINE.format(amt=_fmt_usd(inv.close_amount_usd)))
        lines.append(t.INV_MIN_AMOUNT_LINE.format(amt=_fmt_usd(inv.min_payment_usd)))
    lines += [
        "",
        t.INV_PAYMENTS_RECEIVED.format(n=inv.payments_count),
        t.INV_COLLECTED.format(amt=fmt_amount(inv.collected_usd)),
    ]
    if inv.description:
        lines += ["", f"💬 {html.escape(inv.description)}"]
    lines += [
        "",
        t.INV_ANYONE_PAY.format(ccy=ccy_label, perm_anon=perm_anon, extra=extra),
        "",
        t.INV_SHARE_HINT,
        link,
    ]

    desc_btn = t.INV_EDIT_DESC if inv.description else t.INV_ADD_DESC
    media_btn = t.INV_EDIT_MEDIA if inv.media_file_id else t.INV_ADD_MEDIA
    anon_btn = t.INV_ANON_TOGGLE.format(state=(t.CHEQUES_LIMITS_YES if inv.anonymous_allowed else t.CHEQUES_LIMITS_NO))
    comm_btn = t.INV_COMMENTS_TOGGLE.format(state=(t.CHEQUES_LIMITS_YES if inv.comments_allowed else t.CHEQUES_LIMITS_NO))
    reward_btn = t.INV_REWARD_TOGGLE.format(state=(t.INV_STATE_ON if inv.reward_message else t.INV_STATE_OFF))

    qr_btn = (
        InlineKeyboardButton(text=t.INV_HIDE_QR, callback_data=f"inv:page:{inv.id}")
        if qr_shown else
        InlineKeyboardButton(text=t.INV_SHOW_QR, callback_data=f"inv:qrshow:{inv.id}")
    )
    rows = [
        [InlineKeyboardButton(text=t.INV_SHARE,
                              switch_inline_query=f"invshare {inv.slug}")],
        [qr_btn],
        [InlineKeyboardButton(text=t.INV_EDIT_CCY, callback_data=f"inv:edit_cur:{inv.id}")],
        [
            InlineKeyboardButton(text=desc_btn, callback_data=f"inv:edit_desc:{inv.id}"),
            InlineKeyboardButton(text=media_btn, callback_data=f"inv:media:{inv.id}"),
        ],
        [
            InlineKeyboardButton(text=t.INV_CLOSE_AMOUNT_BTN, callback_data=f"inv:edit_close:{inv.id}"),
            InlineKeyboardButton(text=t.INV_MIN_AMOUNT_BTN, callback_data=f"inv:edit_min:{inv.id}"),
        ],
        [
            InlineKeyboardButton(text=anon_btn, callback_data=f"inv:toggle_anon:{inv.id}"),
            InlineKeyboardButton(text=comm_btn, callback_data=f"inv:toggle_comments:{inv.id}"),
        ],
        [InlineKeyboardButton(text=reward_btn, callback_data=f"inv:reward:{inv.id}")],
        [InlineKeyboardButton(text=t.INV_CLOSE_BTN, callback_data=f"inv:close_ask:{inv.id}")],
        [InlineKeyboardButton(text=t.BACK, callback_data="inv:open")],
    ]
    text = "\n".join(lines)
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    # QR-режим: текст + link-preview с QR (приоритетнее медиа).
    if qr_shown:
        image_url = None
        try:
            from app.services.qr_service import render_wallet_qr
            from app.bot.cards import _upload_card_png
            png = render_wallet_qr(link)
            image_url = await _upload_card_png(png, title=f"InvoiceQR/{inv.slug}")
        except Exception as exc:
            log.warning("invoice qr failed: %r", exc)
        if image_url:
            from aiogram.types import LinkPreviewOptions
            await push_text_panel(
                bot=bot, chat_id=chat_id, user_id=uid, text=text,
                reply_markup=kb, parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(
                    url=image_url, prefer_large_media=True, show_above_text=True),
            )
            return
        # фоллбэк — обычный текст
    # Кастомное медиа — отдельным media-сообщением (как у чеков).
    if not qr_shown and inv.media_file_id:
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
            common = dict(caption=text[:1024], reply_markup=kb, parse_mode="HTML")
            if thread_key:
                common["message_thread_id"] = thread_key
            mt = (inv.media_type or "photo").lower()
            if mt == "animation":
                sent = await bot.send_animation(chat_id, inv.media_file_id, **common)
            else:
                sent = await bot.send_photo(chat_id, inv.media_file_id, **common)
            if sent and sent.message_id:
                set_panel_id(chat_id, uid, sent.message_id, thread_key)
            return
        except Exception as exc:
            log.warning("invoice media panel failed: %r", exc)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text=text,
        reply_markup=kb, parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Архив
# ---------------------------------------------------------------------------

async def _render_active_list(*, bot, chat_id, uid, uname):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        items = await inv_svc.list_active(db, user.id)
    rows = []
    for inv in items:
        label = t.INV_ACTIVE_LIST_LINE.format(kind=(t.INV_KIND_MULTI if inv.kind=='multi' else t.INV_KIND_SINGLE), amt=fmt_amount(inv.collected_usd))
        rows.append([InlineKeyboardButton(text=label, callback_data=f"inv:page:{inv.id}")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="inv:open")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_ACTIVE_LIST_TITLE,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


async def _render_archive_list(*, bot, chat_id, uid, uname):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        items = await inv_svc.list_archived(db, user.id)
    rows = []
    for inv in items:
        label = t.INV_ARCHIVE_LIST_LINE.format(kind=(t.INV_KIND_MULTI if inv.kind=='multi' else t.INV_KIND_SINGLE), n=inv.payments_count, amt=fmt_amount(inv.collected_usd))
        rows.append([InlineKeyboardButton(text=label, callback_data=f"inv:arch_open:{inv.id}")])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="inv:open")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_ARCHIVE_LIST_TITLE,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


async def render_archived_invoice(*, bot, chat_id, uid, uname, invoice_id):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        inv = await inv_svc.get_by_id(db, invoice_id)
        if inv is None or inv.creator_user_id != user.id:
            return
    kind_title = t.INV_KIND_MULTI_TITLE if inv.kind == "multi" else t.INV_KIND_SINGLE_TITLE
    collected = fmt_amount(inv.collected_usd)
    collected_line = (
        t.INV_COLLECTED.format(amt=collected)
        + (f" / {fmt_amount(inv.close_amount_usd)} USD" if inv.close_amount_usd else "")
    )
    lines = [
        f"<b>📝 {kind_title}</b>", "",
        t.INV_PAYMENTS_RECEIVED.format(n=inv.payments_count),
        collected_line,
    ]
    if inv.description:
        lines += ["", f"💬 {html.escape(inv.description)}"]
    rows = [
        [InlineKeyboardButton(text=t.INV_SHARE_RESULTS,
                              switch_inline_query=f"invresult {inv.slug}")],
        [InlineKeyboardButton(text=t.INV_DELETE_FROM_ARCHIVE, callback_data=f"inv:arch_del_ask:{inv.id}")],
        [InlineKeyboardButton(text=t.BACK, callback_data="inv:archive")],
    ]
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text="\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML", disable_web_preview=True,
    )


# ---------------------------------------------------------------------------
# Callback router
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("inv:"))
async def invoices_callback(callback: CallbackQuery):
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return
    action = callback.data.split(":", 1)[1]
    bot = callback.bot
    chat_id = callback.message.chat.id
    uid = callback.from_user.id
    uname = callback.from_user.username

    async def _ans(text=None, alert=False):
        try:
            if text:
                await callback.answer(text, show_alert=alert)
            else:
                ack(callback)
        except TelegramBadRequest:
            pass

    if action == "noop":
        await _ans(); return

    # Платёжный флоу (Phase 2) — делегируем.
    if action.startswith("pay"):
        await _pay_callback(action, bot=bot, chat_id=chat_id, uid=uid, uname=uname, ans=_ans)
        return

    if action == "open":
        await _ans()
        await render_invoices_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "create":
        await _ans()
        await _render_pick_type(bot=bot, chat_id=chat_id, uid=uid); return
    if action == "active":
        await _ans()
        await _render_active_list(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "archive":
        await _ans()
        await _render_archive_list(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action.startswith("type:"):
        kind = action.split(":", 1)[1]
        d = _draft.setdefault(uid, {"selected": [], "accept_any": False, "page": 0, "mode": "new"})
        d["kind"] = "single" if kind == "single" else "multi"
        d["mode"] = "new"
        # Изначально ничего не выбрано — юзер выбирает сам.
        await _ans()
        await _render_currency_select(bot=bot, chat_id=chat_id, uid=uid); return

    if action.startswith("cur_toggle:"):
        sym = action.split(":", 1)[1].upper()
        d = _draft.get(uid)
        if not d:
            await _ans(); return
        d["accept_any"] = False
        sel = d["selected"]
        if any(c["symbol"].upper() == sym for c in sel):
            d["selected"] = [c for c in sel if c["symbol"].upper() != sym]
        else:
            meta = await inv_svc.resolve_currency(sym)
            if meta:
                d["selected"].append(meta)
        await _ans()
        await _render_currency_select(bot=bot, chat_id=chat_id, uid=uid); return

    if action == "cur_any":
        d = _draft.get(uid)
        if d:
            d["accept_any"] = not d.get("accept_any", False)
            if d["accept_any"]:
                d["selected"] = []
        await _ans()
        await _render_currency_select(bot=bot, chat_id=chat_id, uid=uid); return

    if action == "cur_add":
        _set_pending(uid, "add_currency", 0)
        await _ans()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_ADD_CCY_TITLE,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="inv:cur_back"),
            ]]), parse_mode="HTML",
        ); return

    if action.startswith("cur_page:"):
        try:
            d = _draft.get(uid)
            if d:
                d["page"] = int(action.split(":", 1)[1])
        except ValueError:
            pass
        await _ans()
        await _render_currency_select(bot=bot, chat_id=chat_id, uid=uid); return

    if action == "cur_back":
        await _ans()
        await _render_currency_select(bot=bot, chat_id=chat_id, uid=uid); return

    if action == "cur_next":
        d = _draft.get(uid)
        if not d or (not d.get("accept_any") and not d.get("selected")):
            await _ans(t.INV_PICK_AT_LEAST_ONE, alert=True); return
        await _ans()
        await _render_close_amount(bot=bot, chat_id=chat_id, uid=uid); return

    if action == "cur_save":
        d = _draft.get(uid)
        if not d or d.get("mode") != "edit":
            await _ans(); return
        if not d.get("accept_any") and not d.get("selected"):
            await _ans(t.INV_PICK_AT_LEAST_ONE, alert=True); return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, d["invoice_id"])
            if inv and inv.creator_user_id == user.id:
                inv.accept_any = bool(d.get("accept_any"))
                if inv.accept_any:
                    inv.accepted_currencies_json = None
                else:
                    inv_svc.save_currencies(inv, d["selected"])
                await db.commit()
        iid = d["invoice_id"]
        _draft.pop(uid, None)
        await _ans()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid); return

    if action == "close_min":
        d = _draft.get(uid)
        if d is not None:
            d["close_usd"] = inv_svc.MIN_CLOSE_USD
        await _ans()
        await _render_min_amount(bot=bot, chat_id=chat_id, uid=uid); return
    if action == "close_nolimit":
        d = _draft.get(uid)
        if d is not None:
            d["close_usd"] = None
        await _ans()
        await _render_min_amount(bot=bot, chat_id=chat_id, uid=uid); return
    if action == "close_back":
        await _ans()
        await _render_close_amount(bot=bot, chat_id=chat_id, uid=uid); return
    if action == "min_nolimit":
        d = _draft.get(uid)
        if d is not None:
            d["min_usd"] = None
        await _ans()
        await _finalize_create(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action.startswith("page:"):
        try:
            iid = int(action.split(":", 1)[1])
        except ValueError:
            await _ans(); return
        await _ans()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid); return

    if action.startswith("arch_open:"):
        try:
            iid = int(action.split(":", 1)[1])
        except ValueError:
            await _ans(); return
        await _ans()
        await render_archived_invoice(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid); return

    if action.startswith("qrshow:"):
        await _ans()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                                  invoice_id=int(action.split(":", 1)[1]), qr_shown=True); return

    if action.startswith("edit_cur:"):
        iid = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if not inv or inv.creator_user_id != user.id:
                await _ans(); return
            _draft[uid] = {
                "mode": "edit", "invoice_id": iid, "page": 0,
                "accept_any": bool(inv.accept_any),
                "selected": [] if inv.accept_any else inv_svc.parse_currencies(inv),
            }
        await _ans()
        await _render_currency_select(bot=bot, chat_id=chat_id, uid=uid); return

    if action.startswith("edit_desc:"):
        iid = int(action.split(":", 1)[1])
        _set_pending(uid, "description", iid)
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            has_desc = bool(inv and inv.description)
        rows = []
        if has_desc:
            rows.append([InlineKeyboardButton(text=t.INV_DEL_DESC, callback_data=f"inv:desc_del:{iid}")])
        rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"inv:page:{iid}")])
        await _ans()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_ADD_DESC_TITLE.format(n=inv_svc.MAX_DESCRIPTION_LEN),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
        ); return

    if action.startswith("desc_del:"):
        iid = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                inv.description = None
                await db.commit()
        _clear_pending(uid)
        await _ans()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid); return

    if action.startswith("media_del:"):
        iid = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                inv.media_file_id = None; inv.media_type = None
                await db.commit()
        _clear_pending(uid)
        await _ans()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid); return

    if action.startswith("edit_reward:") or action.startswith("reward:"):
        iid = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            has_reward = bool(inv and inv.reward_message)
        _set_pending(uid, "reward", iid)
        rows = []
        if has_reward:
            rows.append([InlineKeyboardButton(text=t.INV_DEL_REWARD, callback_data=f"inv:reward_del:{iid}")])
        rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"inv:page:{iid}")])
        await _ans()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_REWARD_TITLE.format(n=inv_svc.MAX_REWARD_LEN),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
        ); return

    if action.startswith("reward_del:"):
        iid = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                inv.reward_message = None
                await db.commit()
        _clear_pending(uid)
        await _ans()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid); return

    if action.startswith("edit_close:"):
        iid = int(action.split(":", 1)[1])
        _set_pending(uid, "close_amount_edit", iid)
        await _ans()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t.INV_MIN_CLOSE_BTN.format(amt=fmt_amount(inv_svc.MIN_CLOSE_USD)),
                                  callback_data=f"inv:setclose_min:{iid}")],
            [InlineKeyboardButton(text=t.INV_NO_LIMIT, callback_data=f"inv:setclose_no:{iid}")],
            [InlineKeyboardButton(text=t.BACK, callback_data=f"inv:page:{iid}")],
        ])
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_CLOSE_TITLE2.format(amt=fmt_amount(inv_svc.MIN_CLOSE_USD)),
            reply_markup=kb, parse_mode="HTML",
        ); return

    if action.startswith("edit_min:"):
        iid = int(action.split(":", 1)[1])
        _set_pending(uid, "min_amount_edit", iid)
        await _ans()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t.INV_NO_LIMIT, callback_data=f"inv:setmin_no:{iid}")],
            [InlineKeyboardButton(text=t.BACK, callback_data=f"inv:page:{iid}")],
        ])
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_MIN_AMOUNT_TITLE,
            reply_markup=kb, parse_mode="HTML",
        ); return

    if action.startswith("setclose_min:") or action.startswith("setclose_no:") \
            or action.startswith("setmin_no:"):
        kind_a, iid_s = action.split(":", 1)
        iid = int(iid_s)
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                if kind_a == "setclose_min":
                    inv.close_amount_usd = inv_svc.MIN_CLOSE_USD
                elif kind_a == "setclose_no":
                    inv.close_amount_usd = None
                elif kind_a == "setmin_no":
                    inv.min_payment_usd = None
                await db.commit()
        _clear_pending(uid)
        await _ans()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid); return

    if action.startswith("media:"):
        iid = int(action.split(":", 1)[1])
        _pending.pop(uid, None)
        _pending_media[uid] = iid
        pending_state.mark(uid)
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            has_media = bool(inv and inv.media_file_id)
        rows = []
        if has_media:
            rows.append([InlineKeyboardButton(text=t.INV_DEL_MEDIA, callback_data=f"inv:media_del:{iid}")])
        rows.append([InlineKeyboardButton(text=t.BACK, callback_data=f"inv:page:{iid}")])
        await _ans()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_ADD_MEDIA_TITLE,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
        ); return

    if action.startswith("toggle_anon:") or action.startswith("toggle_comments:"):
        kind_a, iid_s = action.split(":", 1)
        iid = int(iid_s)
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                if kind_a == "toggle_anon":
                    inv.anonymous_allowed = not inv.anonymous_allowed
                else:
                    inv.comments_allowed = not inv.comments_allowed
                await db.commit()
        await _ans()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid); return

    if action.startswith("close_ask:"):
        iid = int(action.split(":", 1)[1])
        await _ans()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_CLOSE_CONFIRM,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.INV_BTN_CLOSE_YES, callback_data=f"inv:close_do:{iid}"),
                InlineKeyboardButton(text=t.INV_BTN_CANCEL, callback_data=f"inv:page:{iid}"),
            ]]), parse_mode="HTML",
        ); return

    if action.startswith("close_do:"):
        iid = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                await inv_svc.close_invoice(db, inv)
        await _ans()
        await render_invoices_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return

    if action.startswith("arch_del_ask:"):
        iid = int(action.split(":", 1)[1])
        await _ans()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_DEL_CONFIRM,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.INV_BTN_DELETE_YES, callback_data=f"inv:arch_del_do:{iid}"),
                InlineKeyboardButton(text=t.INV_BTN_CANCEL, callback_data=f"inv:arch_open:{iid}"),
            ]]), parse_mode="HTML",
        ); return

    if action.startswith("arch_del_do:"):
        iid = int(action.split(":", 1)[1])
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                await inv_svc.delete_invoice(db, inv)
        await _ans()
        await _render_archive_list(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return


# ---------------------------------------------------------------------------
# Текстовый / медиа ввод
# ---------------------------------------------------------------------------

@router.message(lambda m: bool(
    m.from_user and (m.photo or m.animation) and m.from_user.id in _pending_media
))
async def invoice_media_input(message: Message):
    if not message.bot or not message.from_user:
        return
    uid = message.from_user.id
    iid = _pending_media.get(uid)
    file_id = None; mtype = None
    if message.photo:
        file_id = message.photo[-1].file_id; mtype = "photo"
    elif message.animation:
        file_id = message.animation.file_id; mtype = "animation"
    if not file_id or not iid:
        return
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, message.from_user.username)
        inv = await inv_svc.get_by_id(db, iid)
        if inv and inv.creator_user_id == user.id:
            inv.media_file_id = file_id; inv.media_type = mtype
            await db.commit()
    _pending_media.pop(uid, None)
    try:
        await message.delete()
    except Exception:
        pass
    await render_invoice_page(
        bot=message.bot, chat_id=message.chat.id, uid=uid,
        uname=message.from_user.username, invoice_id=iid,
    )


@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/")
    and m.from_user.id in _pending))
async def invoice_text_input(message: Message):
    if not message.bot or not message.from_user:
        return
    uid = message.from_user.id
    if not pending_state.fresh(uid):
        _clear_pending(uid); pending_state.clear(uid); return
    field, iid = _pending.get(uid, ("", 0))
    raw = (message.text or "").strip()
    bot = message.bot
    chat_id = message.chat.id
    uname = message.from_user.username

    async def _del():
        try:
            await message.delete()
        except Exception:
            pass

    if field == "add_currency":
        meta = await inv_svc.resolve_currency(raw)
        if not meta:
            await message.reply(t.INV_CCY_NOT_FOUND)
            return
        d = _draft.get(uid)
        if d is None:
            return
        d["accept_any"] = False
        if not any(c["symbol"].upper() == meta["symbol"].upper() for c in d["selected"]):
            if len(d["selected"]) >= inv_svc.MAX_CURRENCIES:
                await message.reply(t.INV_MAX_CCY.format(n=inv_svc.MAX_CURRENCIES))
                return
            d["selected"].append(meta)
        _clear_pending(uid)
        await _del()
        await _render_currency_select(bot=bot, chat_id=chat_id, uid=uid)
        return

    if field in ("close_amount", "close_amount_edit", "min_amount", "min_amount_edit"):
        try:
            val = Decimal(raw.replace(",", "."))
        except (InvalidOperation, ValueError):
            await message.reply(t.INV_ENTER_USD)
            return
        if val <= 0:
            await message.reply(t.SVC_SEND_AMOUNT_POSITIVE)
            return
        if field.startswith("close") and val < inv_svc.MIN_CLOSE_USD:
            await message.reply(t.INV_MIN_USD.format(amt=fmt_amount(inv_svc.MIN_CLOSE_USD)))
            return
        await _del()
        if field == "close_amount":
            d = _draft.get(uid)
            if d is not None:
                d["close_usd"] = val
            await _render_min_amount(bot=bot, chat_id=chat_id, uid=uid)
        elif field == "min_amount":
            d = _draft.get(uid)
            if d is not None:
                d["min_usd"] = val
            await _finalize_create(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            # редактирование существующего
            async with SessionLocal() as db:
                user = await _ledger.ensure_user(db, uid, uname)
                inv = await inv_svc.get_by_id(db, iid)
                if inv and inv.creator_user_id == user.id:
                    if field == "close_amount_edit":
                        inv.close_amount_usd = val
                    else:
                        inv.min_payment_usd = val
                    await db.commit()
            _clear_pending(uid)
            await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid)
        return

    if field == "description":
        if len(raw) > inv_svc.MAX_DESCRIPTION_LEN:
            await message.reply(t.INV_MAX_DESC.format(n=inv_svc.MAX_DESCRIPTION_LEN))
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                inv.description = raw
                await db.commit()
        _clear_pending(uid)
        await _del()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid)
        return

    if field == "reward":
        if len(raw) > inv_svc.MAX_REWARD_LEN:
            await message.reply(t.INV_MAX_DESC.format(n=inv_svc.MAX_REWARD_LEN))
            return
        async with SessionLocal() as db:
            user = await _ledger.ensure_user(db, uid, uname)
            inv = await inv_svc.get_by_id(db, iid)
            if inv and inv.creator_user_id == user.id:
                inv.reward_message = raw
                await db.commit()
        _clear_pending(uid)
        await _del()
        await render_invoice_page(bot=bot, chat_id=chat_id, uid=uid, uname=uname, invoice_id=iid)
        return


async def build_invoice_inline_create_result(text: str, *, bot=None):
    """Inline-подсказка «Выставить счёт» рядом с подсказкой чека — юзер
    выбирает, что создать. Счёт создаётся при выборе (chosen_inline_result),
    on-chain действий нет (просто запись в БД)."""
    from aiogram.types import (
        InlineQueryResultArticle, InputTextMessageContent, LinkPreviewOptions,
    )
    from app.bot.handlers.cheques import _parse_inline_query
    parsed = _parse_inline_query(text)
    if not parsed:
        return None
    amount = parsed["amount"]
    meta = await inv_svc.resolve_currency(parsed["currency"])
    if not meta:
        return None
    sym = meta["symbol"]
    title = t.INV_OFFER_TITLE.format(amt=fmt_amount(amount), sym=display_ticker(sym))
    desc = t.INV_OFFER_DESC.format(amt=fmt_amount(amount), sym=display_ticker(sym))
    placeholder = t.INV_CREATING
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.INV_CREATING, callback_data="inv:noop")]])
    thumb = None
    try:
        from app.bot.cards import get_inline_icon_url
        thumb = await get_inline_icon_url("receive")
    except Exception:
        thumb = None
    kwargs = dict(
        id=f"invnew_{sym}_{amount}"[:60], title=title, description=desc,
        input_message_content=InputTextMessageContent(
            message_text=placeholder, parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True)),
        reply_markup=kb)
    if thumb:
        kwargs["thumbnail_url"] = thumb
        kwargs["thumbnail_width"] = 256
        kwargs["thumbnail_height"] = 256
    return InlineQueryResultArticle(**kwargs)


async def build_invoice_inline_open_result(*, bot=None):
    """Пустой инлайн-запрос → предложить открытый счёт (любые валюты, без суммы)."""
    from aiogram.types import (
        InlineQueryResultArticle, InputTextMessageContent, LinkPreviewOptions,
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.INV_CREATING, callback_data="inv:noop")]])
    thumb = None
    try:
        from app.bot.cards import get_inline_icon_url
        thumb = await get_inline_icon_url("receive")
    except Exception:
        thumb = None
    kwargs = dict(
        id="invopen", title=t.INV_OFFER_OPEN_TITLE,
        description=t.INV_OFFER_OPEN_DESC,
        input_message_content=InputTextMessageContent(
            message_text=t.INV_CREATING, parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True)),
        reply_markup=kb)
    if thumb:
        kwargs["thumbnail_url"] = thumb
        kwargs["thumbnail_width"] = 256
        kwargs["thumbnail_height"] = 256
    return InlineQueryResultArticle(**kwargs)


@router.chosen_inline_result(F.result_id == "invopen")
async def invoice_open_chosen(chosen, bot: Bot):
    if not chosen.inline_message_id:
        return
    uid = chosen.from_user.id
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, chosen.from_user.username)
        inv = await inv_svc.create_invoice(
            db, user=user, kind="multi", currencies=[], accept_any=True,
            close_amount_usd=None, min_payment_usd=None,
        )
        inv.inline_message_id = chosen.inline_message_id
        await db.commit()
        slug = inv.slug
    me = await bot.me()
    link = f"https://t.me/{me.username}?start=invoice_{slug}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.INV_PAY_BTN, url=link)]])
    try:
        await bot.edit_message_text(
            inline_message_id=chosen.inline_message_id,
            text=t.INV_OPEN_MSG,
            parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        log.warning("open invoice inline edit failed: %r", exc)


@router.chosen_inline_result(F.result_id.startswith("invnew_"))
async def invoice_chosen_inline(chosen, bot: Bot):
    if not chosen.inline_message_id or not (chosen.result_id or "").startswith("invnew_"):
        return
    from app.bot.handlers.cheques import _parse_inline_query
    parsed = _parse_inline_query(chosen.query or "")
    if not parsed:
        return
    amount = parsed["amount"]
    meta = await inv_svc.resolve_currency(parsed["currency"])
    if not meta:
        try:
            await bot.edit_message_text(
                inline_message_id=chosen.inline_message_id,
                text=t.INV_CCY_UNSUPPORTED.format(ccy=parsed['currency']))
        except Exception:
            pass
        return
    sym = meta["symbol"]
    uid = chosen.from_user.id
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, chosen.from_user.username)
        inv = await inv_svc.create_invoice(
            db, user=user, kind="multi", currencies=[meta], accept_any=False,
            close_amount_usd=None, min_payment_usd=None, fixed_amount=amount,
        )
        inv.inline_message_id = chosen.inline_message_id
        await db.commit()
        slug = inv.slug
    me = await bot.me()
    link = f"https://t.me/{me.username}?start=invoice_{slug}"
    text = t.INV_AMOUNT_MSG.format(amt=fmt_amount(amount), sym=display_ticker(sym))
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.INV_PAY_BTN, url=link)]])
    try:
        await bot.edit_message_text(
            inline_message_id=chosen.inline_message_id, text=text,
            parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        log.warning("invoice inline create edit failed: %r", exc)


async def build_invoice_inline_result(slug: str, *, bot=None, result_mode: bool = False):
    """Inline-результат для «Поделиться счётом» (кнопка Оплатить) или
    «Поделиться результатами» (закрытый счёт, без кнопки)."""
    from aiogram.types import (
        InlineQueryResultArticle, InputTextMessageContent, LinkPreviewOptions,
    )
    async with SessionLocal() as db:
        inv = await inv_svc.get_by_slug(db, slug)
    if inv is None:
        return None
    kind_word = t.INV_KIND_MULTI if inv.kind == "multi" else t.INV_KIND_SINGLE
    me = await bot.me() if bot else None
    bot_un = (me.username if me else "SegmnBot")

    if result_mode:
        collected = fmt_amount(inv.collected_usd)
        line = (t.INV_COLLECTED.format(amt=collected)
                + (f" / {fmt_amount(inv.close_amount_usd)} USD" if inv.close_amount_usd else ""))
        text = t.INV_CLOSED_MSG.format(kind=kind_word, n=inv.payments_count, line=line)
        if inv.description:
            text += f"\n\n💬 {html.escape(inv.description)}"
        content = InputTextMessageContent(
            message_text=text, parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True))
        return InlineQueryResultArticle(
            id=f"invres_{slug}"[:60], title=t.INV_SHARE_RESULTS,
            description=t.INV_RESULTS_DESC.format(kind=kind_word, amt=collected),
            input_message_content=content)

    # Активный счёт — кнопка Оплатить.
    if inv.status.value != "active":
        return None
    if inv.fixed_amount is not None:
        _ccs = inv_svc.parse_currencies(inv)
        _fsym = _ccs[0]["symbol"] if _ccs else ""
        text = t.INV_FIXED_MSG.format(amt=fmt_amount(inv.fixed_amount), sym=display_ticker(_fsym))
    else:
        text = t.INV_KIND_MSG.format(kind=kind_word)
    if inv.description:
        text += f"\n\n💬 {html.escape(inv.description)}"
    link = f"https://t.me/{bot_un}?start=invoice_{slug}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.INV_PAY_BTN, url=link)]])

    # Если к счёту добавлено медиа (фото/GIF) — шлём его в share-сообщение.
    if inv.media_file_id and inv.media_type in {"photo", "animation"}:
        from aiogram.types import (
            InlineQueryResultCachedPhoto, InlineQueryResultCachedMpeg4Gif,
        )
        common = dict(
            id=f"invshare_{slug}"[:60], caption=text,
            parse_mode="HTML", reply_markup=kb)
        if inv.media_type == "photo":
            return InlineQueryResultCachedPhoto(photo_file_id=inv.media_file_id, **common)
        return InlineQueryResultCachedMpeg4Gif(mpeg4_file_id=inv.media_file_id, **common)

    content = InputTextMessageContent(
        message_text=text, parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True))
    return InlineQueryResultArticle(
        id=f"invshare_{slug}"[:60], title=t.INV_SHARE,
        description=t.INV_SHARE_DESC.format(kind=kind_word), input_message_content=content,
        reply_markup=kb)


# ===========================================================================
# Phase 2: ОПЛАТА счёта (on-chain)
# ===========================================================================

async def _user_accounts(uid: int, uname: str | None):
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        accs = await _ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
    return user, accs


async def handle_pay_deeplink(*, bot, message, slug: str):
    """Точка входа из /start invoice_<slug>. Вне тем — в корне чата."""
    uid = message.from_user.id
    uname = message.from_user.username
    async with SessionLocal() as db:
        inv = await inv_svc.get_by_slug(db, slug)
    if inv is None or inv.status.value != "active":
        await message.answer(t.INV_NOT_FOUND)
        return
    # Весь флоу оплаты держим в теме, где юзер открыл счёт (deeplink), а НЕ
    # в теме выбранного кошелька — иначе экраны «уезжают» в чужой топик и
    # выглядит будто по тапу ничего не происходит.
    _pay[uid] = {
        "slug": slug, "invoice_id": inv.id,
        "topic_id": getattr(message, "message_thread_id", None),
    }
    await _render_pay_wallets(bot=bot, chat_id=message.chat.id, uid=uid, uname=uname)


_PAY_WALLETS_PER_PAGE = 5


async def _render_pay_wallets(*, bot, chat_id, uid, uname, page: int = 0):
    user, accs = await _user_accounts(uid, uname)
    if not accs:
        # Кошелька нет — не подсовываем пустой авто-кошелёк, а предлагаем
        # создать/импортировать прямо здесь.
        from app.bot.keyboards import crypto_empty_keyboard
        lang = getattr(user, "language", "ru") or "ru"
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_NO_WALLET, reply_markup=crypto_empty_keyboard(lang),
            parse_mode="HTML",
        )
        return
    from app.bot.handlers.profile import _fetch_wallet_coins, _ton_display_label
    per = _PAY_WALLETS_PER_PAGE
    pages = max(1, (len(accs) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    chunk = accs[page * per:(page + 1) * per]
    rows = []
    for acc in chunk:
        try:
            coins, _ = await _fetch_wallet_coins(acc)
            total_usd = sum((c.get("usd_value") or Decimal("0")) for c in coins)
        except Exception:
            total_usd = Decimal("0")
        label = f"{_ton_display_label(acc)} (~{total_usd.quantize(Decimal('0.01'))} $)"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"inv:paywallet:{acc.id}")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="‹", callback_data=f"inv:paywallets_pg:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="inv:paynoop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="›", callback_data=f"inv:paywallets_pg:{page + 1}"))
        rows.append(nav)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_PICK_WALLET,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
    )


def _invoice_accepts(inv, sym: str) -> bool:
    if inv.accept_any:
        return True
    return any(c.get("symbol", "").upper() == sym.upper() for c in inv_svc.parse_currencies(inv))


async def _render_pay_currency(*, bot, chat_id, uid, uname):
    st = _pay.get(uid) or {}
    from app.bot.handlers.profile import _fetch_wallet_coins
    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        accs = await _ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
        inv = await inv_svc.get_by_id(db, st.get("invoice_id"))
    acc = next((a for a in accs if a.id == st.get("wallet_id")), None)
    if acc is None or inv is None:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_WALLET_UNAVAIL,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="inv:paywallets")]]),
            parse_mode="HTML")
        return
    # Экраны оплаты остаются в теме, где открыли счёт (st["topic_id"]),
    # НЕ переключаемся в тему выбранного кошелька.
    _pt = st.get("topic_id")
    coins, _ = await _fetch_wallet_coins(acc)
    st["coins"] = {c["symbol"].upper(): c for c in coins}

    # Фикс-счёт (инлайн): валюта и сумма заданы — сразу к подтверждению.
    if inv.fixed_amount is not None:
        ccs = inv_svc.parse_currencies(inv)
        fix_sym = (ccs[0]["symbol"].upper() if ccs else None)
        coin = st["coins"].get(fix_sym) if fix_sym else None
        # Для GRAM/TON нужен запас на газ сверх суммы (жетоны идут gasless).
        _need_fix = Decimal(inv.fixed_amount) + (
            _TON_GAS_MIN if fix_sym == "TON" else Decimal("0")
        )
        if not coin or (coin.get("amount") or 0) < _need_fix:
            await push_text_panel(
                bot=bot, chat_id=chat_id, user_id=uid,
                text=t.INV_NEED_FIXED.format(amt=fmt_amount(inv.fixed_amount), sym=display_ticker(fix_sym), gas=(t.INV_GAS_SUFFIX if fix_sym=='TON' else '')),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=t.BACK, callback_data="inv:paywallets")]]),
                parse_mode="HTML", message_thread_id=_pt)
            return
        st["currency"] = fix_sym
        st["amount"] = Decimal(inv.fixed_amount)
        await _render_pay_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    # Доступные = принимаемые счётом ∩ есть на кошельке (>0).
    avail = []
    for c in coins:
        _s = (c.get("symbol") or "").upper()
        _amt = c.get("amount") or Decimal("0")
        if _amt <= 0 or not _invoice_accepts(inv, c["symbol"]):
            continue
        # GRAM/TON не предлагаем, если не хватит даже на газ. Жетоны идут через
        # gasless (relay платит газ) — доступны при любом балансе GRAM.
        if _s == "TON" and _amt <= _TON_GAS_MIN:
            continue
        avail.append(c)
    if not avail:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_NO_CCY_ON_WALLET,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="inv:paywallets")]]),
            parse_mode="HTML", message_thread_id=_pt)
        return
    # Если одна валюта — сразу к сумме.
    if len(avail) == 1:
        st["currency"] = avail[0]["symbol"].upper()
        await _render_pay_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    rows = []
    btns = [InlineKeyboardButton(text=display_ticker(c["symbol"].upper()), callback_data=f"inv:payccy:{c['symbol'].upper()}") for c in avail]
    for i in range(0, len(btns), 3):
        rows.append(btns[i:i + 3])
    rows.append([InlineKeyboardButton(text=t.BACK, callback_data="inv:paywallets")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_PICK_PAY_CCY,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
        message_thread_id=_pt)


async def _render_pay_amount(*, bot, chat_id, uid, uname):
    st = _pay.get(uid) or {}
    sym = st.get("currency")
    coin = (st.get("coins") or {}).get(sym)
    if not coin:
        await _render_pay_currency(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        await _ledger.ensure_user(db, uid, uname)
        inv = await inv_svc.get_by_id(db, st.get("invoice_id"))
    unit = coin.get("unit_usd")
    bal = coin.get("amount") or Decimal("0")
    bal_usd = coin.get("usd_value") or Decimal("0")
    # min: max(сетевой 0.01$, invoice.min_payment) в монете.
    min_usd = inv.min_payment_usd or Decimal("0.01")
    min_amt = (min_usd / unit) if (unit and unit > 0) else Decimal("0.01")
    min_usd_disp = (min_amt * unit) if unit else min_usd
    _pending_pay_amount.add(uid); _pending_pay_comment.discard(uid); pending_state.mark(uid)
    rows = [
        [InlineKeyboardButton(
            text=t.INV_MIN_COIN_BTN.format(amt=_fmt_coin(min_amt), sym=display_ticker(sym), usd=_fmt_coin(min_usd_disp)),
            callback_data="inv:paymin")],
        [InlineKeyboardButton(text=t.INV_CHANGE_CCY, callback_data="inv:paycurrency")],
    ]
    st["min_amt"] = str(min_amt)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_AMOUNT_PROMPT.format(sym=display_ticker(sym), min_amt=_fmt_coin(min_amt), min_usd=_fmt_coin(min_usd_disp), bal=_fmt_coin(bal), bal_usd=_fmt_coin(bal_usd)),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
        message_thread_id=st.get("topic_id"))


def _fmt_coin(v: Decimal) -> str:
    v = Decimal(v)
    if v == 0:
        return "0"
    q = v.quantize(Decimal("0.0001")) if v >= 1 else v.quantize(Decimal("0.00000001"))
    return fmt_amount(q)


async def _render_pay_confirm(*, bot, chat_id, uid, uname):
    st = _pay.get(uid) or {}
    sym = st.get("currency"); amount = st.get("amount")
    coin = (st.get("coins") or {}).get(sym) or {}
    unit = coin.get("unit_usd")
    usd = (amount * unit) if (unit and amount) else None
    async with SessionLocal() as db:
        inv = await inv_svc.get_by_id(db, st.get("invoice_id"))
    _pending_pay_amount.discard(uid); _pending_pay_comment.discard(uid)
    usd_s = f" (${_fmt_coin(usd)})" if usd else ""
    lines = [
        t.INV_CONFIRM_TITLE, "",
        t.INV_YOU_SEND.format(amt=_fmt_coin(amount), sym=display_ticker(sym), usd=usd_s),
    ]
    if st.get("comment"):
        lines += ["", f"💬 {html.escape(st['comment'])}"]
    lines += ["", t.INV_CONFIRM_Q]
    rows = [[InlineKeyboardButton(text=t.INV_PAY_AMOUNT_BTN.format(amt=_fmt_coin(amount), sym=display_ticker(sym)), callback_data="inv:paydo", style="success")]]
    if inv and inv.anonymous_allowed:
        rows.append([InlineKeyboardButton(
            text=t.INV_PAY_ANON_BTN.format(state=(t.CHEQUES_LIMITS_YES if st.get('anon') else t.CHEQUES_LIMITS_NO)),
            callback_data="inv:payanon")])
    if inv and inv.comments_allowed:
        ctext = t.INV_REMOVE_COMMENT if st.get("comment") else t.INV_ADD_COMMENT
        rows.append([InlineKeyboardButton(text=ctext, callback_data="inv:paycomment")])
    if inv and inv.fixed_amount is None:
        rows.append([InlineKeyboardButton(text=t.INV_CHANGE_AMOUNT, callback_data="inv:paychangeamt")])
        rows.append([InlineKeyboardButton(text=t.BACK, callback_data="inv:paycurrency")])
    else:
        rows.append([InlineKeyboardButton(text=t.BACK, callback_data="inv:paywallets")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid, text="\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML",
        message_thread_id=st.get("topic_id"))


async def _execute_payment(*, bot, chat_id, uid, uname):
    st = _pay.get(uid) or {}
    sym = st.get("currency"); amount = st.get("amount")
    coin = (st.get("coins") or {}).get(sym) or {}
    unit = coin.get("unit_usd")
    usd = (amount * unit) if (unit and amount) else Decimal("0")
    async with SessionLocal() as db:
        payer = await _ledger.ensure_user(db, uid, uname)
        accs = await _ledger.get_active_accounts_by_type(db, payer.id, AccountType.TON_WALLET)
        payer_acc = next((a for a in accs if a.id == st.get("wallet_id")), None)
        inv = await inv_svc.get_by_id(db, st.get("invoice_id"))
        if inv is None or payer_acc is None or not payer_acc.encrypted_secret:
            await bot.send_message(chat_id, t.INV_PAY_NO_WALLET)
            return
        # Кошелёк-получатель: тот, с которого создан счёт (по теме создания),
        # иначе — основной, иначе — первый.
        from sqlalchemy import select as _sel
        from app.db.models import Account as _Acc
        creator_primary = None
        if inv.creator_topic_id:
            creator_primary = (await db.execute(
                _sel(_Acc).where(
                    _Acc.user_id == inv.creator_user_id,
                    _Acc.account_type == AccountType.TON_WALLET,
                    _Acc.is_active.is_(True),
                    _Acc.topic_id == inv.creator_topic_id,
                ).limit(1))).scalar_one_or_none()
        if creator_primary is None:
            creator_primary = (await db.execute(
                _sel(_Acc).where(
                    _Acc.user_id == inv.creator_user_id,
                    _Acc.account_type == AccountType.TON_WALLET,
                    _Acc.is_active.is_(True), _Acc.is_favorite.is_(True),
                ).limit(1))).scalar_one_or_none()
        if creator_primary is None:
            creator_primary = (await db.execute(
                _sel(_Acc).where(
                    _Acc.user_id == inv.creator_user_id,
                    _Acc.account_type == AccountType.TON_WALLET,
                    _Acc.is_active.is_(True)).order_by(_Acc.id.asc()).limit(1))).scalar_one_or_none()
        from app.db.models import User as _User
        creator = (await db.execute(_sel(_User).where(_User.id == inv.creator_user_id))).scalar_one_or_none()
    if creator_primary is None:
        await bot.send_message(chat_id, t.INV_CREATOR_NO_WALLET)
        return

    # Комиссия 0.5% со всех платежей, в валюте платежа.
    fee_amount = Decimal("0")
    if unit and unit > 0:
        fee_amount = (amount * inv_svc.INVOICE_FEE_PCT)

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=t.INV_SENDING.format(amt=_fmt_coin(amount), sym=display_ticker(sym)),
        reply_markup=None, parse_mode="HTML", message_thread_id=st.get("topic_id"))

    from app.services import send_service
    try:
        seed = _cipher.decrypt(payer_acc.encrypted_secret)
        master = coin.get("master_address") or None
        decimals = coin.get("decimals")
        await send_service.execute_transfer(
            seed_phrase=seed, from_address=payer_acc.external_ref,
            to_address=creator_primary.external_ref, symbol=sym, amount=amount,
            memo="invoice-pay",
            fee_amount=fee_amount if fee_amount > 0 else None,
            fee_symbol=sym if fee_amount > 0 else None,
            jetton_master=master if sym != "TON" else None,
            jetton_decimals=decimals if sym != "TON" else None,
        )
    except Exception as e:
        log.exception("invoice pay failed: %r", e)
        await bot.send_message(chat_id, t.INV_PAY_ERROR.format(e=repr(e))[:300])
        return

    # Запись платежа + апдейт счёта + авто-закрытие.
    async with SessionLocal() as db:
        from app.db.models import InvoicePayment
        inv2 = await inv_svc.get_by_id(db, st.get("invoice_id"))
        pay = InvoicePayment(
            invoice_id=inv2.id, payer_user_id=payer.id, amount=amount,
            currency=sym, usd_value=usd, comment=st.get("comment"),
            anonymous=bool(st.get("anon")),
        )
        db.add(pay)
        inv2.collected_usd = Decimal(inv2.collected_usd or 0) + usd
        inv2.payments_count = (inv2.payments_count or 0) + 1
        closed = False
        if inv2.kind == "single":
            closed = True
        elif inv2.close_amount_usd and Decimal(inv2.collected_usd) >= Decimal(inv2.close_amount_usd):
            closed = True
        if closed:
            from datetime import datetime
            from app.db.models import InvoiceStatus
            inv2.status = InvoiceStatus.CLOSED
            inv2.closed_at = datetime.utcnow()
        await db.commit()
        reward = inv2.reward_message
        creator_topic = inv2.creator_topic_id

    # Payment succeeded — drop the pending-pay state so a repeat "pay" tap
    # (old inline button / re-entry) can't charge the payer a second time.
    _pay.pop(uid, None)

    # Реф-награда: 15% от комиссии счёта — рефоводу плательщика (non-fatal).
    if fee_amount and fee_amount > 0:
        try:
            from app.services import referral_service, fee_ledger_service
            # Учёт дохода: комиссия счёта.
            await fee_ledger_service.income(
                "invoice", usd * inv_svc.INVOICE_FEE_PCT, note=sym,
            )
            async with SessionLocal() as _rdb:
                _payer = await _ledger.ensure_user(_rdb, uid, uname)
                await referral_service.accrue_fee_usd(
                    _rdb, _payer,
                    fee_usd=usd * inv_svc.INVOICE_FEE_PCT,
                    share=referral_service.INVOICE_FEE_REFERRAL_SHARE,
                    source="invoice_fee", fee_currency=sym, fee_amount=fee_amount,
                    bot=bot,
                )
        except Exception:
            log.exception("invoice referral accrue failed (non-fatal)")

    # Уведомление плательщику — в топик его кошелька.
    payer_topic = getattr(payer_acc, "topic_id", None)
    pay_text = t.INV_YOU_PAID.format(amt=_fmt_coin(amount), sym=display_ticker(sym))
    if reward:
        pay_text += f"\n\n💬 {html.escape(reward)}"
    again_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.INV_PAY_AGAIN,
                             callback_data=f"inv:payagain:{st.get('invoice_id')}:{payer_acc.id}")]])
    try:
        kw = dict(chat_id=chat_id, text=pay_text, parse_mode="HTML", reply_markup=again_kb)
        if payer_topic:
            kw["message_thread_id"] = payer_topic
        await bot.send_message(**kw)
    except Exception:
        await bot.send_message(chat_id, pay_text, parse_mode="HTML", reply_markup=again_kb)

    # Уведомление создателю.
    if creator:
        if st.get("anon"):
            who = t.INV_ANON_PAYER
        else:
            uname_disp = payer.username
            who = (f'<a href="tg://user?id={payer.telegram_id}">'
                   f'{html.escape(uname_disp or str(payer.telegram_id))}</a>')
        ctext = t.INV_CREATOR_NOTIFY.format(who=who, amt=_fmt_coin(amount), sym=display_ticker(sym))
        if st.get("comment"):
            ctext += f"\n\n💬 {html.escape(st['comment'])}"
        try:
            kw = dict(chat_id=creator.telegram_id, text=ctext, parse_mode="HTML")
            if creator_topic:
                kw["message_thread_id"] = creator_topic
            await bot.send_message(**kw)
        except Exception:
            try:
                await bot.send_message(creator.telegram_id, ctext, parse_mode="HTML")
            except Exception:
                pass
    _pay.pop(uid, None)


async def _pay_callback(action, *, bot, chat_id, uid, uname, ans):
    if action == "paynoop":
        await ans(); return
    if action == "paywallets":
        await ans(); await _render_pay_wallets(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("paywallets_pg:"):
        try:
            _pg = int(action.split(":", 1)[1])
        except ValueError:
            _pg = 0
        await ans()
        await _render_pay_wallets(bot=bot, chat_id=chat_id, uid=uid, uname=uname, page=_pg)
        return
    if action == "paycurrency":
        await ans(); await _render_pay_currency(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("paywallet:"):
        st = _pay.get(uid)
        if not st:
            await ans(t.INV_SESSION_EXPIRED, True); return
        st["wallet_id"] = int(action.split(":", 1)[1])
        await ans(); await _render_pay_currency(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action.startswith("payccy:"):
        st = _pay.get(uid)
        if not st:
            await ans(t.INV_SESSION_EXPIRED, True); return
        st["currency"] = action.split(":", 1)[1].upper()
        await ans(); await _render_pay_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "paymin":
        st = _pay.get(uid) or {}
        st["amount"] = Decimal(st.get("min_amt", "0"))
        await ans(); await _render_pay_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "paychangeamt":
        await ans(); await _render_pay_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "payanon":
        st = _pay.get(uid) or {}
        st["anon"] = not st.get("anon", False)
        await ans(); await _render_pay_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "paycomment":
        st = _pay.get(uid) or {}
        if st.get("comment"):
            st["comment"] = None
            await ans(); await _render_pay_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
        _pending_pay_comment.add(uid); _pending_pay_amount.discard(uid); pending_state.mark(uid)
        await ans()
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t.INV_ADD_COMMENT_TITLE.format(n=inv_svc.MAX_COMMENT_LEN),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t.BACK, callback_data="inv:payback_confirm")]]),
            parse_mode="HTML", message_thread_id=(_pay.get(uid) or {}).get("topic_id")); return
    if action == "payback_confirm":
        _pending_pay_comment.discard(uid)
        await ans(); await _render_pay_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return
    if action == "paydo":
        await ans()
        # Serialize per payer: a double-tap on "pay" must not run the transfer
        # twice. _execute_payment also clears the pending state on success so a
        # later repeat tap finds nothing to pay.
        async with keyed_lock(f"invpay:{uid}"):
            await _execute_payment(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    if action.startswith("payagain:"):
        _, iid_s, wid_s = action.split(":")
        _pay[uid] = {"invoice_id": int(iid_s), "wallet_id": int(wid_s)}
        await ans(); await _render_pay_currency(bot=bot, chat_id=chat_id, uid=uid, uname=uname); return


@router.message(lambda m: bool(
    m.from_user and m.text and not m.text.startswith("/") and (
        m.from_user.id in _pending_pay_amount or m.from_user.id in _pending_pay_comment)))
async def invoice_pay_text(message: Message):
    if not message.bot or not message.from_user:
        return
    uid = message.from_user.id
    uname = message.from_user.username
    bot = message.bot
    chat_id = message.chat.id
    raw = (message.text or "").strip()
    if not pending_state.fresh(uid):
        _pending_pay_amount.discard(uid); _pending_pay_comment.discard(uid)
        pending_state.clear(uid); return
    st = _pay.get(uid)
    if not st:
        return
    if uid in _pending_pay_comment:
        if len(raw) > inv_svc.MAX_COMMENT_LEN:
            await message.reply(t.INV_MAX_COMMENT.format(n=inv_svc.MAX_COMMENT_LEN))
            return
        st["comment"] = raw
        _pending_pay_comment.discard(uid)
        try:
            await message.delete()
        except Exception:
            pass
        await _render_pay_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    # сумма
    try:
        val = Decimal(raw.replace(",", "."))
    except (InvalidOperation, ValueError):
        await message.reply(t.INV_ENTER_NUMBER); return
    if val <= 0:
        await message.reply(t.SVC_SEND_AMOUNT_POSITIVE); return
    sym = st.get("currency")
    coin = (st.get("coins") or {}).get(sym) or {}
    # Минимум оплаты: глобальный флор (0.001 USD), конвертированный в
    # оплачиваемую монету по её курсу. Без этого проходили «пылинки».
    unit_usd = coin.get("unit_usd") or Decimal("0")
    if unit_usd > 0:
        min_coin = inv_svc.MIN_PAYMENT_FLOOR_USD / unit_usd
        if val < min_coin:
            await message.reply(t.INV_MIN_PAY.format(
                min=_fmt_coin(min_coin), sym=display_ticker(sym)))
            return
    bal = coin.get("amount") or Decimal("0")
    if val > bal:
        await message.reply(t.INV_INSUFFICIENT.format(sym=display_ticker(sym), bal=_fmt_coin(bal))); return
    st["amount"] = val
    _pending_pay_amount.discard(uid)
    try:
        await message.delete()
    except Exception:
        pass
    await _render_pay_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
