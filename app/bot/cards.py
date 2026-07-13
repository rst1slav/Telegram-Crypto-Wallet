"""
High-level "send notification card" helpers for the bot.

A card is rendered to PNG with Pillow, uploaded to the card-hosting web
service (app.web `/upload`), and the returned image URL is attached to a
normal message via `link_preview_options` so Telegram fetches and caches it
(Yona-style large preview above the text). The image URL is cached in memory
per card identity so identical cards aren't re-uploaded.
"""

from __future__ import annotations

import logging
import os
from decimal import Decimal

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup

from app.services.http_client import get_http_client
from app.services.card_service import (
    ConversionCard,
    ReceivedCard,
    render_conversion_card,
    render_off_loop,
    render_received_card,
)

_log = logging.getLogger(__name__)

# Cache: card identity → Telegram file_id. Reused across users.
_card_file_id_cache: dict[str, str] = {}

# Cache: card identity → uploaded image URL (`https://.../i/<id>.png`). Reused
# across users so the same deposit amount doesn't re-upload every time.
_card_image_url_cache: dict[str, str] = {}

# Cache для иконок inline-результатов: kind → uploaded image URL.
_inline_icon_url_cache: dict[str, str] = {}

# Upload endpoint of moneybot-web (matches handlers/transactions.py).
_CARD_UPLOAD_URL = os.getenv(
    "CARD_UPLOAD_URL",
    (os.getenv("PUBLIC_BASE_URL", "").rstrip("/") + "/upload") if os.getenv("PUBLIC_BASE_URL") else "",
).rstrip("/")
_CARD_UPLOAD_TOKEN = os.getenv("CARD_UPLOAD_TOKEN", "")


async def _upload_card_png(png_bytes: bytes, title: str = "Received") -> str | None:
    """POST PNG to /upload, return public image_url (or None on failure)."""
    if not _CARD_UPLOAD_URL:
        return None
    try:
        files = {"image": ("card.png", png_bytes, "image/png")}
        data = {"title": title, "description": ""}
        if _CARD_UPLOAD_TOKEN:
            data["x_upload_token"] = _CARD_UPLOAD_TOKEN
        r = await get_http_client().post(_CARD_UPLOAD_URL, files=files, data=data, timeout=15)
        r.raise_for_status()
        payload = r.json()
        image_url = payload.get("image_url")
        if isinstance(image_url, str) and image_url.startswith("http"):
            return image_url
        _log.warning("card upload: unexpected payload: %r", payload)
    except Exception as exc:
        _log.warning("card upload failed: %r", exc)
    return None


def _card_key(card: ReceivedCard) -> str:
    return (
        f"received|{card.currency}|{card.amount}|"
        f"{card.base_label or card.usd_label}"
    )


def _render_inline_icon(kind: str) -> bytes:
    """
    Генерим квадратную PNG-иконку (200×200, чёрный rounded-rect фон +
    белая фигура) для inline-результатов.

      • 'convert' → две стрелки по диагонали (↘ ↖) — конвертер курсов
      • 'send'    → стрелка вверх (📤) — чек
      • 'receive' → стрелка вниз (📥) — счёт (invoice)
      • 'profile' → силуэт человека — share профиля
    """
    from PIL import Image, ImageDraw
    SIZE = 256
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        (0, 0, SIZE - 1, SIZE - 1), radius=58, fill=(0, 122, 255, 255),
    )
    white = (235, 235, 235, 255)
    stroke = max(14, SIZE // 18)

    if kind == "send":
        # Контейнер с открытой крышкой + стрелка вверх (отправка/чек).
        cx = SIZE // 2
        # Стрелка ↑
        d.polygon([
            (cx, 60),
            (cx - 50, 110), (cx - 22, 110),
            (cx - 22, 165), (cx + 22, 165),
            (cx + 22, 110), (cx + 50, 110),
        ], fill=white)
        # «Подставка» снизу как у твоих иконок.
        d.rounded_rectangle(
            (50, 175, SIZE - 51, 210), radius=8,
            outline=white, width=stroke - 4,
        )
    elif kind == "receive":
        cx = SIZE // 2
        d.polygon([
            (cx - 50, 90), (cx + 50, 90),
            (cx + 22, 90), (cx + 22, 130),
            (cx + 50, 130),
            (cx, 180),
            (cx - 50, 130),
            (cx - 22, 130), (cx - 22, 90),
        ], fill=white)
        d.rounded_rectangle(
            (50, 195, SIZE - 51, 222), radius=8,
            outline=white, width=stroke - 4,
        )
    elif kind == "profile":
        cx = SIZE // 2
        # Голова (круг).
        d.ellipse((cx - 38, 60, cx + 38, 136), fill=white)
        # Плечи (полуэллипс).
        d.chord(
            (cx - 82, 138, cx + 82, 240), start=180, end=360, fill=white,
        )
    else:  # convert
        cx = SIZE // 2
        # Диагональная стрелка ↖ слева сверху.
        d.line([(70, 70), (140, 140)], fill=white, width=stroke)
        d.polygon([(70, 70), (105, 70), (70, 105)], fill=white)
        # ↘ снизу справа.
        d.line([(186, 186), (116, 116)], fill=white, width=stroke)
        d.polygon([(186, 186), (151, 186), (186, 151)], fill=white)

    import io as _io
    out = _io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


# Папка с пользовательскими PNG-иконками для inline plate. Если файл
# по нужному пути есть — используем его (юзерский дизайн), иначе fallback
# на программную генерацию через _render_inline_icon.
_INLINE_ICONS_DIR = (
    __import__("pathlib").Path(__file__).resolve().parent.parent / "assets" / "icons" / "inline"
)


def _load_inline_icon_png(kind: str) -> bytes | None:
    """Читает <kind>.png из app/assets/icons/inline/, если есть."""
    path = _INLINE_ICONS_DIR / f"{kind}.png"
    if not path.is_file():
        return None
    try:
        return path.read_bytes()
    except Exception as exc:
        _log.warning("inline icon %s: read failed: %r", kind, exc)
        return None


async def get_inline_icon_url(kind: str) -> str | None:
    """
    Lazy-апсыыпает иконку на /upload один раз, дальше отдаёт URL из
    in-memory кэша. Источник PNG:
      1. app/assets/icons/inline/<kind>.png — пользовательский дизайн
      2. fallback на программную генерацию (`_render_inline_icon`)
    """
    cached = _inline_icon_url_cache.get(kind)
    if cached:
        return cached
    png: bytes | None = _load_inline_icon_png(kind)
    if png is None:
        try:
            png = _render_inline_icon(kind)
        except Exception as exc:
            _log.warning("inline icon %s render failed: %r", kind, exc)
            return None
    try:
        url = await _upload_card_png(png, title=f"InlineIcon/{kind}")
        if url:
            _inline_icon_url_cache[kind] = url
            return url
    except Exception as exc:
        _log.warning("inline icon %s upload failed: %r", kind, exc)
    return None


def _format_usd_label(usd_value: Decimal | float | None) -> str:
    # Если цена недоступна — возвращаем пустую строку, чтобы рендерер
    # пропустил subtitle вообще (лучше без подписи, чем «$ ?»).
    if usd_value is None:
        return ""
    val = float(usd_value)
    if abs(val) >= 100:
        return f"$ {val:.0f}"
    if abs(val) >= 1:
        return f"$ {val:.2f}"
    return f"$ {val:.4f}".rstrip("0").rstrip(".")


def _format_amount(amount: Decimal | float) -> str:
    val = Decimal(str(amount))
    q = val.quantize(Decimal("0.000001"))
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


async def get_swap_card_image_url(
    *,
    give: Decimal | float,
    give_sym: str,
    get: Decimal | float,
    get_sym: str,
) -> str | None:
    """Карточка обмена в формате конвертера: две строки (бейдж монеты +
    тикер + сумма) с иконкой-разделителем со стрелками обмена."""
    give_s = _format_amount(give)
    get_s = _format_amount(get)
    card = ConversionCard(
        base=give_sym.upper(), quote=get_sym.upper(),
        base_amount_str=give_s, quote_amount_str=get_s,
    )
    cache_key = f"swapconv|{give_sym}|{give_s}|{get_sym}|{get_s}"
    image_url = _card_image_url_cache.get(cache_key)
    if image_url:
        return image_url
    png_bytes = await render_off_loop(render_conversion_card, card)
    image_url = await _upload_card_png(png_bytes, title=f"Swap/{give_sym}-{get_sym}")
    if image_url:
        _card_image_url_cache[cache_key] = image_url
    return image_url


def peek_received_card_image_url(
    *,
    amount: Decimal | float,
    currency: str,
    usd_value: Decimal | float | None = None,
    base_label: str = "",
) -> str | None:
    """Синхронно отдаёт image_url ТОЛЬКО если он уже в кэше (без рендера/аплоада).
    Нужен, чтобы показать страницу мгновенно и дорисовать картинку фоном."""
    card = ReceivedCard(
        amount=_format_amount(amount),
        currency=currency.upper(),
        usd_label=_format_usd_label(usd_value),
        base_label=base_label,
    )
    return _card_image_url_cache.get(_card_key(card))


async def get_received_card_image_url(
    *,
    amount: Decimal | float,
    currency: str,
    usd_value: Decimal | float | None = None,
    base_label: str = "",
) -> str | None:
    """Render+upload и вернуть image_url, без отправки сообщения.
    Используется например для EDIT-нутого подмешивания link_preview в
    уже отправленный «⏳ Идёт получение…» месседж активатору чека."""
    card = ReceivedCard(
        amount=_format_amount(amount),
        currency=currency.upper(),
        usd_label=_format_usd_label(usd_value),
        base_label=base_label,
    )
    cache_key = _card_key(card)
    image_url = _card_image_url_cache.get(cache_key)
    if image_url:
        return image_url
    png_bytes = await render_off_loop(render_received_card, card)
    image_url = await _upload_card_png(png_bytes, title=f"Received/{card.currency}")
    if image_url:
        _card_image_url_cache[cache_key] = image_url
    return image_url


async def send_received_card(
    *,
    bot: Bot,
    chat_id: int,
    amount: Decimal | float,
    currency: str,
    usd_value: Decimal | float | None = None,
    base_label: str = "",
    caption: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
    message_thread_id: int | None = None,
    disable_notification: bool = False,
) -> int | None:
    """
    Send a "you received X CCY" notification, mirroring the profile/rate-card
    pattern: render the PNG locally, POST it to `/upload`, then send a normal
    text message with the resulting image URL attached via
    `link_preview_options`. Telegram shows the card as a large preview above
    the text (Yona-style), and the cached image_url is reused across users
    for identical cards so re-uploads are cheap.

    Fallback chain:
      1. Upload OK + link-preview send_message OK → done.
      2. Upload failed → send_photo with rendered PNG bytes.
      3. send_message failed (link preview etc.) → plain text send_message.

    `base_label` (e.g. "132.50 UAH") wins over `usd_value` as the subtitle.
    """
    from aiogram.types import BufferedInputFile, LinkPreviewOptions

    card = ReceivedCard(
        amount=_format_amount(amount),
        currency=currency.upper(),
        usd_label=_format_usd_label(usd_value),
        base_label=base_label,
    )
    cache_key = _card_key(card)

    # 1. Resolve a public image URL for the card.
    image_url = _card_image_url_cache.get(cache_key)
    png_bytes: bytes | None = None
    if not image_url:
        png_bytes = await render_off_loop(render_received_card, card)
        image_url = await _upload_card_png(png_bytes, title=f"Received/{card.currency}")
        if image_url:
            _card_image_url_cache[cache_key] = image_url

    # 2. If we got a URL — send as link-preview (Yona pattern).
    if image_url:
        kwargs = dict(
            chat_id=chat_id,
            text=caption or " ",
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_notification=disable_notification,
            link_preview_options=LinkPreviewOptions(
                url=image_url, prefer_large_media=True, show_above_text=True,
            ),
        )
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        sent = await bot.send_message(**kwargs)
        return sent.message_id

    # 3. Upload failed — send the PNG bytes directly via send_photo.
    if png_bytes is None:
        png_bytes = await render_off_loop(render_received_card, card)
    common = dict(
        caption=caption, reply_markup=reply_markup, parse_mode=parse_mode,
        disable_notification=disable_notification,
    )
    if message_thread_id is not None:
        common["message_thread_id"] = message_thread_id
    sent = await bot.send_photo(
        chat_id, BufferedInputFile(png_bytes, filename="received.png"), **common,
    )
    if sent.photo:
        _card_file_id_cache[cache_key] = sent.photo[-1].file_id
    return sent.message_id
