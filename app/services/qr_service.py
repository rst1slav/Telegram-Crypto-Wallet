"""
QR-генератор для адресов кошельков.

Генерит PNG с:
  - модулями со скруглёнными краями (стиль как у Telegram Wallet)
  - белым фоном
  - центральной круглой плашкой с иконкой ракеты (под цвет бренда)
  - небольшими внешними скруглёнными уголками самой картинки

Используется в экране пополнения — карточка отправляется как link preview.
"""

from __future__ import annotations

import io

import qrcode
from qrcode.constants import ERROR_CORRECT_H
from qrcode.image.styledpil import StyledPilImage
from qrcode.image.styles.colormasks import SolidFillColorMask
from qrcode.image.styles.moduledrawers.pil import RoundedModuleDrawer
from PIL import Image, ImageDraw


# Синий код и синий логотип на белом фоне.
QR_FG_COLOR = (0, 122, 255)        # #007AFF — синий бренд
QR_BG_COLOR = (255, 255, 255)


def _rounded_corner_mask(size: tuple[int, int], radius: int) -> Image.Image:
    """Чёрно-белая маска — белые внутри прямоугольника со скруглёнными углами."""
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255,
    )
    return mask




def _draw_carbon_logo(size: int, color: tuple[int, int, int]) -> Image.Image:
    """Силуэт логотипа Segment одним цветом — для центра QR.
    Делегируем общему рендеру SVG-пути в card_service (новый бренд)."""
    from app.services.card_service import _segment_logo
    return _segment_logo(size, color, 255)


# Старое имя — на случай внешних импортов.


def render_wallet_qr(address: str, *, size: int = 800) -> bytes:
    """
    Рендерит QR с адресом TON-кошелька. Возвращает PNG байты.

    Параметры:
      address — TON-адрес (например EQDKR...HTuM)
      size    — итоговая ширина картинки в пикселях
    """
    qr = qrcode.QRCode(
        version=None,
        error_correction=ERROR_CORRECT_H,   # H = 30%, чтобы можно было перекрыть центр иконкой
        box_size=20,
        border=2,
    )
    qr.add_data(address)
    qr.make(fit=True)

    # StyledPilImage по дефолту использует SolidFillColorMask с чёрным
    # front_color и игнорирует fill_color из make_image. Передаём mask
    # явно, чтобы модули реально окрасились в наш брендовый синий.
    img: Image.Image = qr.make_image(
        image_factory=StyledPilImage,
        module_drawer=RoundedModuleDrawer(),
        color_mask=SolidFillColorMask(
            back_color=QR_BG_COLOR, front_color=QR_FG_COLOR,
        ),
    ).convert("RGBA")

    # Подгоняем под нужный размер
    img = img.resize((size, size), Image.LANCZOS)

    # --- Центральная круглая плашка с ракетой ---
    badge_d = int(size * 0.22)        # диаметр плашки
    bx = (size - badge_d) // 2
    by = (size - badge_d) // 2

    # Белая круглая плашка
    badge = Image.new("RGBA", (badge_d, badge_d), (0, 0, 0, 0))
    bd = ImageDraw.Draw(badge)
    bd.ellipse((0, 0, badge_d - 1, badge_d - 1), fill=QR_BG_COLOR)
    img.paste(badge, (bx, by), badge)

    # Логотип Segment Wallet внутри плашки (чуть меньше плашки)
    icon_d = int(badge_d * 0.74)
    logo = _draw_carbon_logo(icon_d, QR_FG_COLOR)
    logo_x = (size - icon_d) // 2
    logo_y = (size - icon_d) // 2
    img.paste(logo, (logo_x, logo_y), logo)

    # --- Скруглённые уголки самой картинки ---
    # Добавим небольшую рамку (padding) и закруглим внешние углы.
    pad = int(size * 0.04)
    framed_size = size + pad * 2
    framed = Image.new("RGBA", (framed_size, framed_size), QR_BG_COLOR)
    framed.paste(img, (pad, pad))

    mask = _rounded_corner_mask((framed_size, framed_size), radius=int(framed_size * 0.06))
    out = Image.new("RGBA", (framed_size, framed_size), (255, 255, 255, 0))
    out.paste(framed, (0, 0), mask)

    buf = io.BytesIO()
    out.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()
