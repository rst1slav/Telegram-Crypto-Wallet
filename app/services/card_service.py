"""
Dynamic 'notification card' renderer (Pillow).

Used for:
  - "you received X currency" notifications (ReceivedCard)
  - TON/USD-style rate snapshots (RateCard) — matches the Yona Figma mock
"""

from __future__ import annotations

import asyncio
import functools
import io
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from app.i18n import display_ticker


# Рендеры (Pillow + matplotlib) — CPU-bound и блокируют event-loop, если звать
# их прямо в async-коде (отсюда лаг кнопок во время рендера карточки/графика).
# Гоняем через ОДИН выделенный воркер: рендер уходит с петли, но строго по
# одному за раз (matplotlib.pyplot НЕ потокобезопасен — параллельные рендеры
# затёрли бы глобальный стейт). Использование:
#   png = await render_off_loop(render_received_card, card)
_RENDER_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="render")


async def render_off_loop(fn, *args, **kwargs):
    """Выполнить CPU-bound рендер вне event-loop (на выделенном потоке)."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _RENDER_POOL, functools.partial(fn, *args, **kwargs)
    )


_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
_FONTS_DIR = _ASSETS_DIR / "fonts"
_CRYPTO_LOGOS_DIR = _ASSETS_DIR / "crypto_logos"
# Готовые растровые лого монет (PNG, кладёт админ). gram.png — официальная
# иконка GRAM; если файл есть, используется как бейдж монеты вместо отрисовки.
_COIN_LOGOS_RASTER_DIR = _ASSETS_DIR / "coin_logos"

try:
    import cairosvg as _cairosvg
except Exception:  # libcairo missing or import error
    _cairosvg = None


@lru_cache(maxsize=512)
def _load_crypto_logo(ticker: str, diameter: int) -> Image.Image | None:
    """Render an SVG logo for `ticker` to a `diameter`x`diameter` RGBA image.

    Returns None if no SVG exists for the ticker or cairosvg is unavailable.
    """
    if _cairosvg is None:
        return None
    svg_path = _CRYPTO_LOGOS_DIR / f"{ticker.upper()}.svg"
    if not svg_path.is_file():
        return None
    try:
        png_bytes = _cairosvg.svg2png(
            url=str(svg_path),
            output_width=diameter,
            output_height=diameter,
        )
    except Exception:
        return None
    return Image.open(io.BytesIO(png_bytes)).convert("RGBA")


# ---------------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------------

# Order matters: first hit wins. Drop HelveticaNeueCyr files in app/assets/fonts/
# for the exact Figma look. Otherwise we fall back to Inter / system bold faces.
_FONT_CANDIDATES_BOLD = [
    _FONTS_DIR / "HelveticaNeueCyr-Bold.ttf",
    _FONTS_DIR / "HelveticaNeueCyr-Heavy.ttf",
    _FONTS_DIR / "Inter-Bold.ttf",
    Path(r"C:\Windows\Fonts\seguibl.ttf"),     # Segoe UI Black
    Path(r"C:\Windows\Fonts\arialbd.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    Path("/System/Library/Fonts/Helvetica.ttc"),
]

_FONT_CANDIDATES_HEAVY = [
    _FONTS_DIR / "HelveticaNeueCyr-Heavy.ttf",
    _FONTS_DIR / "HelveticaNeueCyr-Black.ttf",
    _FONTS_DIR / "Inter-ExtraBold.ttf",
    _FONTS_DIR / "Inter-Black.ttf",
    Path(r"C:\Windows\Fonts\seguibl.ttf"),     # Segoe UI Black
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    _FONTS_DIR / "HelveticaNeueCyr-Bold.ttf",  # fallback to bold
    _FONTS_DIR / "Inter-Bold.ttf",
    Path(r"C:\Windows\Fonts\arialbd.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
]

_FONT_CANDIDATES_MEDIUM = [
    _FONTS_DIR / "HelveticaNeueCyr-Medium.ttf",
    _FONTS_DIR / "HelveticaNeueCyr-Roman.ttf",
    _FONTS_DIR / "Inter-SemiBold.ttf",
    _FONTS_DIR / "Inter-Medium.ttf",
    Path(r"C:\Windows\Fonts\seguisb.ttf"),    # Segoe UI Semibold
    Path(r"C:\Windows\Fonts\segoeui.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
]


@lru_cache(maxsize=64)
def _font(size: int, weight: str = "bold") -> ImageFont.FreeTypeFont:
    if weight == "heavy":
        candidates = _FONT_CANDIDATES_HEAVY
    elif weight == "bold":
        candidates = _FONT_CANDIDATES_BOLD
    else:
        candidates = _FONT_CANDIDATES_MEDIUM
    for p in candidates:
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


@lru_cache(maxsize=32)
def _font_inter(size: int, weight: str = "bold") -> ImageFont.FreeTypeFont:
    """Inter explicitly — for glyphs the HelveticaNeueCyr subset doesn't carry
    (currency symbols, '₿', 'Ξ', minus, etc.)."""
    candidates = (
        _FONTS_DIR / "Inter-Bold.ttf" if weight == "bold" else _FONTS_DIR / "Inter-Medium.ttf",
        _FONTS_DIR / "Inter-SemiBold.ttf",
        _FONTS_DIR / "Inter-Medium.ttf",
    )
    for p in candidates:
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size=size)
            except Exception:
                continue
    return _font(size, weight=weight)


# Glyphs the bundled HelveticaNeueCyr subset is missing — fall back to Inter for these.
_NEEDS_INTER = set("€£¥₽₴₸₺₹₩₿ΞßÐŁ−•·")


def _pick_font(text: str, size: int, weight: str = "bold") -> ImageFont.FreeTypeFont:
    """HelveticaNeueCyr for Latin/digits, Inter for exotic glyphs."""
    if any(ch in _NEEDS_INTER for ch in text):
        return _font_inter(size, weight)
    return _font(size, weight)


# ---------------------------------------------------------------------------
# Mini SVG path parser → polygons (Pillow can fill polygons but not paths)
# ---------------------------------------------------------------------------

_PATH_TOKEN = re.compile(r"[MLHVCSQZAmlhvcsqza]|-?\d*\.?\d+(?:[eE][+-]?\d+)?")


def _svg_path_to_polygons(d: str, samples_per_curve: int = 16) -> list[list[tuple[float, float]]]:
    """
    Parse an SVG `d` attribute into a list of polygons (one per subpath).
    Cubic/quadratic bezier curves are flattened. Supports M, L, H, V, C, S, Q, T, Z.
    Arcs (A) are not implemented — none of the icons we use need them.
    """
    tokens = _PATH_TOKEN.findall(d)
    polygons: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    x = y = start_x = start_y = 0.0
    last_ctrl: tuple[float, float] | None = None
    last_qctrl: tuple[float, float] | None = None
    cmd: str | None = None
    i = 0

    def push():
        nonlocal current
        if current:
            polygons.append(current)
        current = []

    while i < len(tokens):
        t = tokens[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in ("Z", "z"):
                push()
                x, y = start_x, start_y
                last_ctrl = last_qctrl = None
            continue
        if cmd is None:
            i += 1
            continue

        abs_ = cmd.isupper()
        c = cmd.upper()

        if c == "M":
            nx = float(tokens[i]); ny = float(tokens[i + 1]); i += 2
            if not abs_:
                nx += x; ny += y
            push()
            x, y = nx, ny
            start_x, start_y = x, y
            current.append((x, y))
            cmd = "L" if abs_ else "l"
            last_ctrl = last_qctrl = None

        elif c == "L":
            nx = float(tokens[i]); ny = float(tokens[i + 1]); i += 2
            if not abs_:
                nx += x; ny += y
            x, y = nx, ny
            current.append((x, y))
            last_ctrl = last_qctrl = None

        elif c == "H":
            nx = float(tokens[i]); i += 1
            if not abs_:
                nx += x
            x = nx
            current.append((x, y))
            last_ctrl = last_qctrl = None

        elif c == "V":
            ny = float(tokens[i]); i += 1
            if not abs_:
                ny += y
            y = ny
            current.append((x, y))
            last_ctrl = last_qctrl = None

        elif c == "C":
            c1x = float(tokens[i]); c1y = float(tokens[i + 1])
            c2x = float(tokens[i + 2]); c2y = float(tokens[i + 3])
            ex = float(tokens[i + 4]); ey = float(tokens[i + 5]); i += 6
            if not abs_:
                c1x += x; c1y += y
                c2x += x; c2y += y
                ex += x; ey += y
            for s in range(1, samples_per_curve + 1):
                tt = s / samples_per_curve
                mt = 1 - tt
                bx = mt * mt * mt * x + 3 * mt * mt * tt * c1x + 3 * mt * tt * tt * c2x + tt * tt * tt * ex
                by = mt * mt * mt * y + 3 * mt * mt * tt * c1y + 3 * mt * tt * tt * c2y + tt * tt * tt * ey
                current.append((bx, by))
            x, y = ex, ey
            last_ctrl = (c2x, c2y)
            last_qctrl = None

        elif c == "S":
            if last_ctrl is None:
                c1x, c1y = x, y
            else:
                c1x = 2 * x - last_ctrl[0]
                c1y = 2 * y - last_ctrl[1]
            c2x = float(tokens[i]); c2y = float(tokens[i + 1])
            ex = float(tokens[i + 2]); ey = float(tokens[i + 3]); i += 4
            if not abs_:
                c2x += x; c2y += y; ex += x; ey += y
            for s in range(1, samples_per_curve + 1):
                tt = s / samples_per_curve
                mt = 1 - tt
                bx = mt * mt * mt * x + 3 * mt * mt * tt * c1x + 3 * mt * tt * tt * c2x + tt * tt * tt * ex
                by = mt * mt * mt * y + 3 * mt * mt * tt * c1y + 3 * mt * tt * tt * c2y + tt * tt * tt * ey
                current.append((bx, by))
            x, y = ex, ey
            last_ctrl = (c2x, c2y)
            last_qctrl = None

        elif c == "Q":
            qcx = float(tokens[i]); qcy = float(tokens[i + 1])
            ex = float(tokens[i + 2]); ey = float(tokens[i + 3]); i += 4
            if not abs_:
                qcx += x; qcy += y; ex += x; ey += y
            for s in range(1, samples_per_curve + 1):
                tt = s / samples_per_curve
                mt = 1 - tt
                bx = mt * mt * x + 2 * mt * tt * qcx + tt * tt * ex
                by = mt * mt * y + 2 * mt * tt * qcy + tt * tt * ey
                current.append((bx, by))
            x, y = ex, ey
            last_qctrl = (qcx, qcy)
            last_ctrl = None

        elif c == "T":
            if last_qctrl is None:
                qcx, qcy = x, y
            else:
                qcx = 2 * x - last_qctrl[0]
                qcy = 2 * y - last_qctrl[1]
            ex = float(tokens[i]); ey = float(tokens[i + 1]); i += 2
            if not abs_:
                ex += x; ey += y
            for s in range(1, samples_per_curve + 1):
                tt = s / samples_per_curve
                mt = 1 - tt
                bx = mt * mt * x + 2 * mt * tt * qcx + tt * tt * ex
                by = mt * mt * y + 2 * mt * tt * qcy + tt * tt * ey
                current.append((bx, by))
            x, y = ex, ey
            last_qctrl = (qcx, qcy)
            last_ctrl = None

        else:
            # Unknown command — skip remaining tokens for it.
            i += 1

    push()
    return polygons


def _signed_area(pts: list[tuple[float, float]]) -> float:
    """Shoelace formula. Positive = one direction, negative = the other."""
    s = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        s += (x2 - x1) * (y2 + y1)
    return s


def _draw_svg_paths(
    img: Image.Image,
    d: str,
    *,
    fill: tuple[int, int, int],
    alpha: int = 255,
    at: tuple[float, float],
    scale: float,
    viewbox_offset: tuple[float, float] = (0.0, 0.0),
) -> None:
    """
    Rasterize an SVG path string into `img`.

    Multi-subpath shapes are handled via winding-rule heuristics: subpaths with
    the same winding direction as the first one are filled solid; subpaths with
    the opposite direction are treated as holes (cut out of the mask). That
    correctly handles both:
      - the TON logo (outer + 2 inner triangles, all same orientation → all filled)
      - the fire icon (outer + 1 inner counter-rotated subpath → hole)
    """
    polygons = _svg_path_to_polygons(d)
    if not polygons:
        return
    ox, oy = at
    vx, vy = viewbox_offset

    transformed = [
        [(ox + (px - vx) * scale, oy + (py - vy) * scale) for px, py in poly]
        for poly in polygons
        if len(poly) >= 3
    ]
    if not transformed:
        return

    first_sign = 1 if _signed_area(transformed[0]) >= 0 else -1

    mask = Image.new("L", img.size, 0)
    md = ImageDraw.Draw(mask)
    for poly in transformed:
        same_sign = (1 if _signed_area(poly) >= 0 else -1) == first_sign
        md.polygon(poly, fill=255 if same_sign else 0)

    layer = Image.new("RGBA", img.size, (*fill, alpha))
    if img.mode == "RGBA":
        img.paste(layer, (0, 0), mask)
    else:
        img.paste(layer.convert("RGB"), (0, 0), mask)


# ---------------------------------------------------------------------------
# Логотип Segment (новый бренд) — один SVG-path. Рисуем через _draw_svg_paths
# (как TON-глиф), вписывая в квадрат size×size с небольшим паддингом.
# ---------------------------------------------------------------------------
_SVG_SEGMENT_PATH = (
    "M1152.2 389.69L1980.06 949.997C2022.55 978.754 2048 1026.72 2048 1078.02C2048 "
    "1201.64 1910.11 1275.26 1807.4 1206.48L1048.62 698.448L1033.6 691.113C1018.94 "
    "683.952 1002.33 681.771 986.314 684.901L970.263 688.237C942.485 739.892 965.965 "
    "785.756 1014.28 819.011L1443.72 1114.62C1524.72 1170.38 1551.53 1277.72 1506.27 "
    "1365.01L1402.63 1564.88C1369.11 1629.53 1302.35 1670.11 1229.52 1670.11H935.814C923.498 "
    "1670.11 911.407 1666.86 900.759 1660.7L68.1115 1097.03C25.5165 1068.2 0 1020.11 0 "
    "968.672C0 844.776 138.163 770.952 241.158 839.815L1013.76 1356.37C1026.1 1364.62 "
    "1040.61 1369.03 1055.45 1369.03L1074.32 1368.64C1100.76 1317.12 1084.77 1253.97 "
    "1036.99 1221.25L608.683 927.931C525.992 871.302 499.694 761.211 547.863 673.322L654.212 "
    "479.279C688.441 416.826 753.995 378 825.214 378H1120.59C1131.48 378.041 1142.89 "
    "384.044 1152.2 389.69Z"
)


@lru_cache(maxsize=64)
def _segment_logo(size: int, color: tuple[int, int, int], alpha: int = 255) -> Image.Image:
    """RGBA size×size с силуэтом логотипа Segment, залитым color (alpha).
    Пустое (прозрачное), если путь не распарсился. Кешируется."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    polys = _svg_path_to_polygons(_SVG_SEGMENT_PATH)
    pts = [p for poly in polys for p in poly]
    if not pts:
        return img
    min_x = min(p[0] for p in pts); max_x = max(p[0] for p in pts)
    min_y = min(p[1] for p in pts); max_y = max(p[1] for p in pts)
    bw = max(1.0, max_x - min_x); bh = max(1.0, max_y - min_y)
    pad = size * 0.08
    scale = (size - 2 * pad) / max(bw, bh)
    off_x = (size - bw * scale) / 2
    off_y = (size - bh * scale) / 2
    _draw_svg_paths(
        img, _SVG_SEGMENT_PATH, fill=color, alpha=alpha,
        at=(off_x, off_y), scale=scale, viewbox_offset=(min_x, min_y),
    )
    return img


# ---------------------------------------------------------------------------
# "Received X currency" card — Yona-style 1600×1000.
# Vertical gradient (coin-tinted dark top → bright coin bottom),
# glyph watermark, centred amount, base-ccy subtitle. Pure Pillow.
# ---------------------------------------------------------------------------

# Per-coin gradient: (brand_rgb, watermark_glyph).
# Top автоматически — осветлённый brand (см. `_recv_theme`), bottom — сам brand.
# Так все карточки получаются «светлые сверху → насыщенные снизу», в одном
# стиле с экраном кошелька (cyan → blue), просто с тинтом своей монеты.
_RECV_BRAND: dict[str, tuple[tuple[int, int, int], str]] = {
    "USDT":  ((36, 196, 148),  "T"),
    "USDC":  ((39, 117, 202),  "C"),
    "DAI":   ((247, 184, 51),  "D"),
    "BUSD":  ((240, 185, 11),  "B"),
    "TUSD":  ((0, 38, 138),    "T"),
    "USD":   ((43, 160, 90),   "$"),
    "TON":   ((0, 152, 234),   "T"),
    "BTC":   ((247, 147, 26),  "₿"),
    "ETH":   ((98, 126, 234),  "Ξ"),
    "BNB":   ((240, 185, 11),  "B"),
    "SOL":   ((153, 69, 255),  "S"),
    "NOT":   ((130, 130, 130), "N"),
    "DOGS":  ((232, 178, 39),  "D"),
    "TRX":   ((255, 80, 80),   "T"),
    "ARB":   ((40, 161, 244),  "A"),
    "MATIC": ((130, 71, 229),  "M"),
    "MAJOR": ((175, 102, 235), "M"),
    "XRP":   ((90, 105, 120),  "X"),
    "DOGE":  ((188, 159, 71),  "Ð"),
    "SHIB":  ((255, 167, 0),   "S"),
}
# Дефолт — нейтральный голубой бренд Segment (как у экрана кошелька).
_RECV_DEFAULT_BRAND: tuple[tuple[int, int, int], str] = ((0, 122, 255), "•")


def _lighten(rgb: tuple[int, int, int], t: float = 0.65) -> tuple[int, int, int]:
    """Сдвигаем цвет в сторону белого на коэффициент t∈[0..1]."""
    return tuple(int(c + (255 - c) * t) for c in rgb)


_RECV_W = 1600
_RECV_H = 1000


@dataclass
class ReceivedCard:
    amount: str             # "8.009821" — main amount in coin's units
    currency: str           # "USDT" / "TON" / ...
    usd_label: str = ""     # legacy: "$ 8" — used as subtitle if base_label empty
    base_label: str = ""    # preferred: "132.50 UAH" — equivalent in user's base ccy


def _recv_theme(ticker: str) -> tuple[tuple[int, int, int], tuple[int, int, int], str]:
    """Возвращает (top_rgb, bottom_rgb, glyph). top — чуть-чуть осветлённый
    brand, bottom — сам brand. Совсем лёгкий градиент в стиле Segment."""
    brand, glyph = _RECV_BRAND.get(ticker.upper(), _RECV_DEFAULT_BRAND)
    return _lighten(brand, t=0.15), brand, glyph


def _recv_watermark_tile(
    ticker: str, diameter: int, color: tuple[int, int, int],
) -> Image.Image | None:
    """
    Watermark tile. Два пути:
      • Монета с НАСТОЯЩИМ логотипом (TON via hardcoded path, либо есть
        SVG в crypto_logos/<TICKER>.svg) — берём `_coin_badge_for`:
        brand-цвет круг + лого внутри, как у CryptoBot.
      • Монета без логотипа (MAJOR, HMSTR, etc) — чёрный кружок с
        Segment-Wallet-ромбом, чтобы НЕ показывать одинокую букву
        ('M' для MAJOR смотрится как заглушка).
    """
    t = ticker.upper()
    has_real_logo = (t in ("TON", "GRAM")) or (_load_crypto_logo(t, 16) is not None)

    if has_real_logo:
        return _coin_badge_for(t, diameter)

    # Чёрный кружок + логотип Segment (брендовый fallback).
    tile = Image.new("RGBA", (diameter, diameter), (0, 0, 0, 0))
    ImageDraw.Draw(tile).ellipse(
        (0, 0, diameter - 1, diameter - 1), fill=(0, 0, 0, 255),
    )
    inner_d = int(diameter * 0.6)
    inner_off = (diameter - inner_d) // 2
    tile.alpha_composite(
        _segment_logo(inner_d, (255, 255, 255), 255), (inner_off, inner_off),
    )
    return tile


def _draw_recv_watermark(
    img: Image.Image,
    ticker: str,
    glyph_fallback: str,
    *,
    tile: int,
    alpha: float = 0.18,
    color: tuple[int, int, int] = (0, 0, 0),
) -> None:
    """Repeating logo/glyph pattern across the canvas, interleaved rows."""
    logo_tile = _recv_watermark_tile(ticker, tile, color)
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    W, H = img.size
    if logo_tile is not None:
        r, g, b, a = logo_tile.split()
        a = a.point(lambda v: int(v * alpha))
        faded = Image.merge("RGBA", (r, g, b, a))
        spacing_x = int(tile * 1.25)
        spacing_y = int(tile * 1.25)
        for row_idx, y in enumerate(range(-tile, H + tile, spacing_y)):
            offset = spacing_x // 2 if row_idx % 2 else 0
            for x in range(-tile + offset, W + tile, spacing_x):
                layer.alpha_composite(faded, (x, y))
    else:
        ld = ImageDraw.Draw(layer)
        font = _pick_font(glyph_fallback, int(tile * 0.62), weight="bold")
        a8 = int(alpha * 255 * 2)
        for row_idx, y in enumerate(range(-tile, H + tile, tile)):
            offset = tile // 2 if row_idx % 2 else 0
            for x in range(-tile + offset, W + tile, tile):
                ld.text((x, y), glyph_fallback, font=font, fill=(*color, a8))
    img.alpha_composite(layer)


def render_received_card(card: ReceivedCard) -> bytes:
    """
    1600×1000 deposit notification card.

      • vertical gradient: dark-coin-tint at top → bright coin color at bottom
      • repeating real-coin-logo watermark (white-tinted, low alpha)
      • huge bold amount + ticker (Heavy weight), true vertical centre
      • subtitle right under it: equivalent in user's base ccy
    """
    SS = 1
    s = lambda v: int(round(v * SS))   # noqa: E731

    W, H = _RECV_W * SS, _RECV_H * SS

    # «Реальное» лого — есть SVG-файл в crypto_logos или хардкод-путь TON.
    t_upper = (card.currency or "").upper()
    has_real_logo = (t_upper in ("TON", "GRAM")) or (_load_crypto_logo(t_upper, 16) is not None)

    if has_real_logo:
        # Брендовый градиент монеты + watermark из coin-бэйджей.
        top_rgb, bot_rgb, glyph = _recv_theme(card.currency)
        bg = _vertical_gradient(W, H, top_rgb, bot_rgb).convert("RGBA")
        _draw_recv_watermark(
            bg, card.currency, glyph,
            tile=s(240), alpha=0.05, color=(0, 0, 0),
        )
    else:
        # Неизвестный жетон — чёрный градиент + Segment Wallet gem
        # watermark (тот же что в rate-карточках, чтобы стиль единый),
        # дополнительно затемнённый до ~3% от исходного 9% = почти
        # неразличимая текстура.
        bg = _vertical_gradient(
            W, H, _RATE_DARK_TOP, _RATE_DARK_BOT,
        ).convert("RGBA")
        wm = _watermark_layer(W, H).copy()
        wr, wg, wb, wa = wm.split()
        wa = wa.point(lambda v: int(v * 0.20))
        wm = Image.merge("RGBA", (wr, wg, wb, wa))
        bg.alpha_composite(wm)

    # --- Layout: amount (huge bold) над subtitle (smaller medium).
    # Padding 8% от ширины канваса — текст никогда не упирается в края.
    # Размер шрифта подбираем адаптивно: стартуем с s(250), уменьшаем
    # шагом пока ink-width не влезет в (W - 2*padding).
    main_text = f"{card.amount} {display_ticker(card.currency.upper())}"
    subtitle = (card.base_label or card.usd_label or "").strip()
    side_pad = int(W * 0.08)
    max_text_w = W - 2 * side_pad

    probe = ImageDraw.Draw(bg)
    main_size = s(250)
    while main_size > s(90):
        candidate = _pick_font(main_text, main_size, weight="heavy")
        w = probe.textbbox((0, 0), main_text, font=candidate, anchor="mm")
        if (w[2] - w[0]) <= max_text_w:
            main_font = candidate
            break
        main_size -= s(8)
    else:
        main_font = _pick_font(main_text, main_size, weight="heavy")

    sub_font = _pick_font(subtitle, s(82), weight="medium") if subtitle else None
    main_bbox = probe.textbbox((0, 0), main_text, font=main_font, anchor="mm")
    main_h = main_bbox[3] - main_bbox[1]

    sub_h = 0
    if subtitle:
        sub_bbox = probe.textbbox((0, 0), subtitle, font=sub_font, anchor="mm")
        sub_h = sub_bbox[3] - sub_bbox[1]

    gap = s(70)  # реальный воздух между двумя строками, не «впритык».

    cx = W // 2
    # Основная сумма — ровно по центру всегда. Подпись (если есть) идёт
    # под ней, не сдвигая основную: визуально якорь = главная цифра.
    centre_y = H // 2
    main_cy = centre_y
    sub_cy = centre_y + (main_h + gap + sub_h) // 2 if subtitle else 0

    # Soft drop-shadow под основной суммой.
    shadow = Image.new("RGBA", bg.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).text(
        (cx, main_cy + s(6)), main_text, font=main_font,
        fill=(0, 0, 0, int(0.20 * 255)), anchor="mm",
    )
    shadow = shadow.filter(ImageFilter.BoxBlur(10 * SS))
    bg.alpha_composite(shadow)

    ImageDraw.Draw(bg).text(
        (cx, main_cy), main_text, font=main_font,
        fill=(255, 255, 255, 255), anchor="mm",
    )

    if subtitle:
        sub_layer = Image.new("RGBA", bg.size, (0, 0, 0, 0))
        ImageDraw.Draw(sub_layer).text(
            (cx, sub_cy), subtitle, font=sub_font,
            fill=(255, 255, 255, int(0.75 * 255)), anchor="mm",
        )
        bg.alpha_composite(sub_layer)

    final = bg.resize((_RECV_W, _RECV_H), Image.BICUBIC).convert("RGB")
    out = io.BytesIO()
    final.save(out, format="PNG", compress_level=1)
    return out.getvalue()


def cache_path_for(card: ReceivedCard) -> Path:
    safe_amt = card.amount.replace(".", "_").replace(" ", "")
    safe_ccy = card.currency.upper()
    safe_sub = (card.base_label or card.usd_label).replace("$", "")
    safe_sub = safe_sub.replace(" ", "").replace(".", "_")
    return Path("cards") / f"received_{safe_ccy}_{safe_amt}_{safe_sub}.png"


def render_to_disk(card: ReceivedCard) -> Path:
    path = cache_path_for(card)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(render_received_card(card))
    return path


# ---------------------------------------------------------------------------
# Rate card — TON/USD-style with gradient bg + watermark + SVG-icon paths
# ---------------------------------------------------------------------------

# Icon SVG paths copied verbatim from the Figma React export. ViewBox sizes
# noted next to each so we can scale them precisely.
_SVG_TON_VIEWBOX = (90, 90)
_SVG_TON_PATH = (
    "M60.3697 24.75H29.6385C23.988 24.75 20.4067 30.8452 23.2493 35.7724L42.2156 "
    "68.6462C43.4532 70.7927 46.5549 70.7927 47.7925 68.6462L66.7626 35.7724"
    "C69.6014 30.8529 66.0201 24.75 60.3735 24.75H60.3697ZM42.2001 58.7879"
    "L38.0696 50.7938L28.1031 32.9685C27.4456 31.8275 28.2578 30.3656 29.6346 "
    "30.3656H42.1963V58.7918L42.2001 58.7879ZM61.8973 32.9646L51.9346 50.7977"
    "L47.8041 58.7879V30.3618H60.3658C61.7426 30.3618 62.5548 31.8237 61.8973 "
    "32.9646Z"
)


_GRAM_BLUE = (59, 158, 229)          # #3B9EE5 — brand blue of the GRAM logo


@lru_cache(maxsize=16)
def _gram_logo_image(diameter: int) -> Image.Image:
    """GRAM coin badge (TON→GRAM rebrand) — rendered as a clean raster PNG:
    blue circle, white brilliant-cut diamond, and a 4-point sparkle in the
    badge colour cut out of its centre. Drawn directly with symmetric polygons
    at 4× supersampling (no SVG-path parser → no distortion), then downscaled."""
    SS = 4
    D = diameter * SS
    img = Image.new("RGBA", (D, D), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((0, 0, D - 1, D - 1), fill=(*_GRAM_BLUE, 255))
    cx = D / 2
    # White diamond — symmetric around the vertical centre.
    diamond = [
        (cx - 0.20 * D, 0.32 * D),
        (cx + 0.20 * D, 0.32 * D),
        (cx + 0.38 * D, 0.46 * D),
        (cx, 0.82 * D),
        (cx - 0.38 * D, 0.46 * D),
    ]
    d.polygon(diamond, fill=(255, 255, 255, 255))
    # 4-point sparkle, drawn in the badge colour so it reads as a cut-out.
    scx, scy = cx, 0.52 * D
    ov = 0.17 * D          # outer radius (tip length)
    inn = 0.06 * D * 0.7071  # inner radius projected onto the diagonals
    star = [
        (scx, scy - ov),
        (scx + inn, scy - inn),
        (scx + ov, scy),
        (scx + inn, scy + inn),
        (scx, scy + ov),
        (scx - inn, scy + inn),
        (scx - ov, scy),
        (scx - inn, scy - inn),
    ]
    d.polygon(star, fill=(*_GRAM_BLUE, 255))
    return img.resize((diameter, diameter), Image.LANCZOS)


@lru_cache(maxsize=16)
def _load_gram_png(diameter: int) -> Image.Image | None:
    """Официальная иконка GRAM из app/assets/coin_logos/gram.png — ресайз до
    `diameter` и обрезка в круг под бейдж монеты. None если файла нет (тогда
    caller рисует логотип через _gram_logo_image)."""
    path = _COIN_LOGOS_RASTER_DIR / "gram.png"
    if not path.is_file():
        return None
    try:
        logo = Image.open(path).convert("RGBA").resize(
            (diameter, diameter), Image.LANCZOS,
        )
    except Exception:
        return None
    mask = Image.new("L", (diameter, diameter), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, diameter - 1, diameter - 1), fill=255)
    out = Image.new("RGBA", (diameter, diameter), (0, 0, 0, 0))
    out.paste(logo, (0, 0), mask)
    return out


_SVG_FIRE_VIEWBOX = (56, 72)
_SVG_FIRE_PATH = (
    "M26.1637 72C20.9043 72 16.3107 71.0569 12.3828 69.1706C8.47712 67.2843 "
    "5.43689 64.6436 3.26214 61.2483C1.08738 57.853 0 53.8807 0 49.3315"
    "C0 46.9348 0.188627 44.8044 0.565881 42.9404C0.965326 41.0763 1.44244 "
    "39.4008 1.99723 37.914C2.5742 36.405 3.15118 34.9847 3.72816 33.6533"
    "C4.30513 32.3218 4.78225 31.0014 5.1595 29.6921C5.53675 28.3828 5.72538 "
    "26.9847 5.72538 25.4979C5.72538 24.7656 5.681 23.9667 5.59223 23.1012"
    "C5.52566 22.2136 5.49237 21.5589 5.49237 21.1373C5.49237 20.405 5.70319 "
    "19.8058 6.12483 19.3398C6.54646 18.8738 7.10125 18.6408 7.78918 18.6408"
    "C8.96533 18.6408 10.1526 18.9958 11.3509 19.706C12.5714 20.4161 13.6588 "
    "21.4036 14.613 22.6685C15.5895 23.9112 16.3329 25.3537 16.8433 26.9958"
    "L15.1789 27.3287C15.7115 26.3967 16.0444 25.5756 16.1775 24.8655"
    "C16.3329 24.1331 16.4105 23.3897 16.4105 22.6352C16.3884 20.4383 15.9778 "
    "18.3523 15.1789 16.3773C14.4022 14.4022 13.4036 12.527 12.1831 10.7517"
    "C10.9847 8.97642 9.73093 7.30097 8.42164 5.72538C8.06657 5.32594 7.80028 "
    "4.9154 7.62275 4.49376C7.44522 4.07212 7.35645 3.65049 7.35645 3.22885"
    "C7.35645 2.16366 7.81137 1.36477 8.72122 0.832178C9.65326 0.277392 "
    "10.9071 0 12.4827 0C15.4119 0 18.4965 0.355062 21.7365 1.06519"
    "C24.9986 1.75312 28.2275 2.8405 31.423 4.32732C34.6408 5.79196 37.6921 "
    "7.66713 40.577 9.95284C43.4619 12.2164 46.0139 14.9126 48.233 18.0416"
    "C50.4743 21.1484 52.2386 24.7101 53.5257 28.7268C54.8128 32.7434 55.4563 "
    "37.2372 55.4563 42.208C55.4563 46.6685 54.7573 50.7295 53.3592 54.3911"
    "C51.9834 58.0527 49.9972 61.1928 47.4008 63.8114C44.8044 66.43 41.7087 "
    "68.4494 38.1137 69.8696C34.5409 71.2899 30.5576 72 26.1637 72ZM26.9293 "
    "62.6463C29.57 62.6463 31.7559 62.0693 33.4868 60.9154C35.2399 59.7614 "
    "36.5492 58.2413 37.4147 56.3551C38.2802 54.4688 38.7129 52.4272 38.7129 "
    "50.2302C38.7129 48.0555 38.2913 45.8696 37.448 43.6727C36.6269 41.4757 "
    "35.3953 39.4452 33.7531 37.5811C32.111 35.7171 30.0693 34.208 27.6283 "
    "33.0541C27.473 32.9875 27.3509 32.9986 27.2621 33.0874C27.1734 33.154 "
    "27.1401 33.2649 27.1623 33.4202C27.4508 36.1498 27.4064 38.6907 27.0291 "
    "41.043C26.6519 43.3731 26.0194 45.1373 25.1318 46.3356C24.7101 45.3814 "
    "24.233 44.4938 23.7004 43.6727C23.19 42.8294 22.5465 42.0638 21.7698 "
    "41.3759C21.6588 41.2871 21.5479 41.2649 21.4369 41.3093C21.3481 41.3315 "
    "21.2927 41.4202 21.2705 41.5756C21.1373 42.5298 20.8266 43.4064 20.3384 "
    "44.2053C19.8502 44.982 19.3176 45.8031 18.7406 46.6685C18.1637 47.5118 "
    "17.6533 48.466 17.2094 49.5312C16.7878 50.5742 16.577 51.828 16.577 "
    "53.2926C16.577 56.0888 17.5201 58.3523 19.4064 60.0832C21.3148 61.792 "
    "23.8225 62.6463 26.9293 62.6463Z"
)


# Palette — taken straight from the Yona.svg export (Figma).
_RATE_GREEN_TOP = (92, 221, 125)     # #5CDD7D — bg gradient top, gain state
_RATE_GREEN_BOT = (43, 188, 80)      # #2BBC50 — bg gradient bottom, gain state
_RATE_RED_TOP = (255, 110, 113)      # #FF6E71 — bg gradient top, loss state
_RATE_RED_BOT = (227, 51, 55)        # #E33337 — bg gradient bottom, loss state
_RATE_DARK_TOP = (2, 199, 242)       # #02C7F2 — bg gradient top, neutral state (cyan)
_RATE_DARK_BOT = (0, 122, 255)       # #007AFF — bg gradient bottom, neutral state (blue)
_RATE_GREEN = (35, 180, 110)         # #23B46E — chart + change%
_RATE_FIRE = (252, 145, 49)          # #FC9131 — flame on gain
_RATE_GRAY = (179, 179, 179)         # #B3B3B3 — labels, USD coin
_RATE_DOLLAR_INK = (140, 140, 140)   # #8C8C8C — slightly darker for the price-row $
_RATE_INK = (16, 12, 12)             # #100C0C — price number
_RATE_TON = (0, 152, 234)            # #0098EA
_RATE_GRID_OPACITY = 0.05            # black @ 5% opacity for dashed grid

# Canvas matches the SVG export exactly so everything inherits the right proportions.
_RATE_W = 1600
_RATE_H = 1000
_RATE_CARD_X = 100
_RATE_CARD_Y = 100
_RATE_CARD_W = 1400
_RATE_CARD_H = 800
_RATE_CARD_R = 90


@dataclass
class RateCard:
    base: str
    quote: str
    price: float
    change_pct: float
    history: list[float] = field(default_factory=list)
    date_labels: list[str] = field(default_factory=list)

    def cache_key(self) -> str:
        h = ",".join(f"{p:.4f}" for p in self.history)
        d = ",".join(self.date_labels)
        return f"rate|{self.base}|{self.quote}|{self.price:.4f}|{self.change_pct:.2f}|{h}|{d}"


def _vertical_gradient(w: int, h: int, top: tuple, bottom: tuple) -> Image.Image:
    img = Image.new("RGB", (w, h), top)
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(top[0] + (bottom[0] - top[0]) * t)
        g = int(top[1] + (bottom[1] - top[1]) * t)
        b = int(top[2] + (bottom[2] - top[2]) * t)
        d.line([(0, y), (w, y)], fill=(r, g, b))
    return img


# Масштаб тайлов водяного знака (вынесено из старого ромба; теперь тайл —
# логотип Segment, см. _segment_logo в _watermark_layer).
_WM_SCALE = 1.3   # 30% larger tiles per feedback


@lru_cache(maxsize=4)
def _watermark_layer(w: int, h: int) -> Image.Image:
    """
    Programmatic watermark matching the Yona.svg pattern.

    The SVG ships two interleaved rows:
      • A-rows: tile origin y-anchored at 935 in SVG coords, x positions every
        181 px starting at 4.
      • B-rows: y = A_y − 50, x positions every 181 px starting at 65
        (shifted +61 px horizontally).
      • A-rows repeat every 150 px vertically; B-rows live exactly halfway
        between each pair of A-rows.
    """
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    fill = (255, 255, 255, int(0.09 * 255))  # slightly less opaque (was 0.12)
    # Тайл водяного знака — логотип Segment (вместо старого ромба), с вшитой
    # полупрозрачностью fill[3].
    wm_tile = _segment_logo(int(90 * _WM_SCALE), (255, 255, 255), fill[3])

    # Larger tiles → spread them ~30% farther apart so they don't overlap.
    row_step = int(300 * _WM_SCALE)   # ≈ 390
    col_step = int(362 * _WM_SCALE)   # ≈ 470
    sec_offset_y = int(150 * _WM_SCALE)
    sec_offset_x = int(181 * _WM_SCALE)

    base_a_y = 935
    a_y = base_a_y
    while a_y > -200:
        a_y -= row_step
    while a_y < h + 200:
        x = 4
        while x > -200:
            x -= col_step
        while x < w + 100:
            layer.alpha_composite(wm_tile, (int(x), int(a_y)))
            x += col_step
        sec_y = a_y - sec_offset_y
        sx = 4 + sec_offset_x
        while sx > -200:
            sx -= col_step
        while sx < w + 100:
            layer.alpha_composite(wm_tile, (int(sx), int(sec_y)))
            sx += col_step
        a_y += row_step
    return layer


def _dashed_hline(
    img: Image.Image,
    x0: int, x1: int, y: int,
    color: tuple[int, int, int], alpha: int = 32,
    dash: int = 16, gap: int = 12, width: int = 3,
) -> None:
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    x = x0
    while x < x1:
        x_end = min(x + dash, x1)
        d.line([(x, y), (x_end, y)], fill=(*color, alpha), width=width)
        x = x_end + gap
    img.alpha_composite(layer)


def _coin_with_path(
    diameter: int,
    bg: tuple[int, int, int],
    glyph_path: str,
    glyph_viewbox: tuple[int, int],
) -> Image.Image:
    """Circle + inner SVG-path glyph centred."""
    img = Image.new("RGBA", (diameter, diameter), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((0, 0, diameter - 1, diameter - 1), fill=bg)
    vw, vh = glyph_viewbox
    scale = diameter / max(vw, vh)
    _draw_svg_paths(
        img,
        glyph_path,
        fill=(255, 255, 255),
        at=((diameter - vw * scale) / 2, (diameter - vh * scale) / 2),
        scale=scale,
    )
    return img


def _theme_for(change_pct: float) -> tuple[tuple, tuple, tuple, tuple]:
    """Returns (bg_top, bg_bot, pct_color, flame_color) for the change direction."""
    if change_pct >= 0:
        return _RATE_GREEN_TOP, _RATE_GREEN_BOT, _RATE_GREEN, _RATE_FIRE
    # Loss: chart label colour is the chart red (#EA3943) so it's visible on the white card.
    return _RATE_RED_TOP, _RATE_RED_BOT, (234, 57, 67), (255, 230, 220)


# ---------------------------------------------------------------------------
# Ticker → icon / symbol metadata.
# Fiat = always gray badge with a currency symbol. Crypto = brand colour with a
# short glyph (or the SVG path for TON). Unknown tickers → gray "?" badge.
# ---------------------------------------------------------------------------

_FIAT_SYMBOLS: dict[str, str] = {
    "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CNY": "¥",
    "RUB": "₽", "UAH": "₴", "BYN": "Br", "PLN": "zł", "UZS": "сум",
    "CAD": "$", "AUD": "$", "CHF": "Fr", "KZT": "₸", "TRY": "₺",
    "INR": "₹", "KRW": "₩", "BRL": "R$", "MXN": "$",
}

# Brand colour + (optional) single-glyph override. None glyph → use first letter.
_CRYPTO_BRAND: dict[str, tuple[tuple[int, int, int], str | None]] = {
    # Majors
    "TON":   ((0, 152, 234),    None),   # rendered via _SVG_TON_PATH
    "BTC":   ((247, 147, 26),   "₿"),
    "ETH":   ((98, 126, 234),   "Ξ"),
    "BNB":   ((240, 185, 11),   "B"),
    "SOL":   ((153, 69, 255),   "S"),
    "XRP":   ((35, 41, 47),     "X"),
    "ADA":   ((11, 99, 207),    "A"),
    "DOGE":  ((188, 159, 71),   "Ð"),
    "TRX":   ((255, 6, 10),     "T"),
    "LINK":  ((37, 90, 220),    "L"),
    "AVAX":  ((227, 32, 50),    "A"),
    "MATIC": ((130, 71, 229),   "M"),
    "DOT":   ((230, 0, 122),    "•"),
    "LTC":   ((189, 189, 189),  "Ł"),
    "BCH":   ((140, 198, 63),   "B"),
    "XMR":   ((255, 102, 0),    "M"),
    "ETC":   ((50, 142, 110),   "E"),
    "ATOM":  ((45, 49, 53),     "A"),
    "NEAR":  ((30, 30, 30),     "N"),
    "ICP":   ((110, 39, 161),   "I"),
    "FIL":   ((10, 168, 217),   "F"),
    "VET":   ((21, 191, 253),   "V"),
    "ALGO":  ((0, 0, 0),        "A"),
    "EOS":   ((0, 0, 0),        "E"),
    "XLM":   ((20, 23, 26),     "X"),
    "HBAR":  ((0, 0, 0),        "H"),
    "ARB":   ((40, 161, 244),   "A"),
    "OP":    ((255, 4, 32),     "O"),
    "APT":   ((1, 18, 18),      "A"),
    "SUI":   ((76, 169, 232),   "S"),
    "TIA":   ((124, 76, 252),   "T"),
    "SEI":   ((131, 26, 75),    "S"),
    "INJ":   ((9, 230, 198),    "I"),
    "STRK":  ((236, 121, 110),  "S"),
    "RNDR":  ((202, 26, 26),    "R"),
    "FET":   ((26, 36, 90),     "F"),
    "GRT":   ((102, 105, 220),  "G"),
    # DeFi
    "AAVE":  ((184, 124, 197),  "A"),
    "MKR":   ((26, 174, 165),   "M"),
    "UNI":   ((255, 7, 127),    "U"),
    "CRV":   ((217, 64, 81),    "C"),
    "COMP":  ((0, 217, 138),    "C"),
    "SNX":   ((0, 209, 255),    "S"),
    "LDO":   ((242, 162, 154),  "L"),
    # Gaming / NFT
    "SAND":  ((0, 132, 245),    "S"),
    "MANA":  ((255, 45, 85),    "M"),
    "AXS":   ((4, 124, 233),    "A"),
    "GALA":  ((61, 70, 110),    "G"),
    "IMX":   ((23, 184, 218),   "I"),
    "FLOW":  ((0, 239, 139),    "F"),
    # Stablecoins
    "USDT":  ((38, 161, 123),   "T"),
    "USDC":  ((39, 117, 202),   "C"),
    "BUSD":  ((240, 185, 11),   "B"),
    "DAI":   ((247, 184, 51),   "D"),
    "TUSD":  ((0, 38, 138),     "T"),
    "FDUSD": ((110, 196, 145),  "F"),
    # Memes
    "SHIB":  ((255, 167, 0),    "S"),
    "PEPE":  ((105, 175, 53),   "P"),
    "WIF":   ((194, 144, 96),   "W"),
    "BONK":  ((250, 140, 22),   "B"),
    "FLOKI": ((242, 167, 78),   "F"),
    "MEW":   ((117, 95, 220),   "M"),
    "POPCAT":((255, 200, 120),  "P"),
    "TURBO": ((255, 100, 100),  "T"),
    "TRUMP": ((221, 30, 30),    "T"),
    "PNUT":  ((211, 145, 79),   "P"),
    # TON-экосистема
    "DOGS":  ((232, 178, 39),   "D"),
    "NOT":   ((28, 28, 28),     "N"),
    "MAJOR": ((175, 102, 235),  "M"),
    "BOLT":  ((46, 192, 222),   "B"),
    "REDO":  ((228, 80, 80),    "R"),
    "DURIK": ((212, 165, 73),   "D"),
    "FPI":   ((63, 105, 224),   "F"),
    "UTYA":  ((150, 197, 92),   "U"),
    "STON":  ((26, 102, 235),   "S"),
    "JETTON":((100, 100, 255),  "J"),
    "HMSTR": ((255, 180, 60),   "H"),
    "CATI":  ((250, 200, 100),  "C"),
    "JUP":   ((255, 174, 70),   "J"),
    "MAJOR": ((175, 102, 235),  "M"),
}


def _is_fiat(ticker: str) -> bool:
    return ticker.upper() in _FIAT_SYMBOLS


def _is_dollar_pegged(ticker: str) -> bool:
    return ticker.upper() in {"USDT", "USDC", "BUSD", "DAI", "TUSD", "USDD", "USD"}


def _coin_with_glyph(
    diameter: int,
    bg: tuple[int, int, int],
    glyph: str,
    fg: tuple[int, int, int] = (255, 255, 255),
) -> Image.Image:
    """Circle badge with a font-rendered glyph centred."""
    img = Image.new("RGBA", (diameter, diameter), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((0, 0, diameter - 1, diameter - 1), fill=bg)
    glyph_font = _pick_font(glyph, int(diameter * 0.55), weight="bold")
    bbox = d.textbbox((0, 0), glyph, font=glyph_font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    d.text(
        ((diameter - tw) // 2 - bbox[0], (diameter - th) // 2 - bbox[1]),
        glyph, font=glyph_font, fill=fg,
    )
    return img


def _coin_badge_for(ticker: str, diameter: int) -> Image.Image:
    """Round badge for a ticker. Tries SVG logo first, then brand-colour glyph fallback."""
    t = (ticker or "").upper()
    if t in ("TON", "GRAM"):
        return _load_gram_png(diameter) or _gram_logo_image(diameter)
    if not _is_fiat(t):
        svg_logo = _load_crypto_logo(t, diameter)
        if svg_logo is not None:
            return svg_logo
    if t in _CRYPTO_BRAND:
        color, glyph_override = _CRYPTO_BRAND[t]
        return _coin_with_glyph(diameter, color, glyph_override or t[0])
    if t in _FIAT_SYMBOLS:
        return _coin_with_glyph(diameter, _RATE_GRAY, _FIAT_SYMBOLS[t])
    return _coin_with_glyph(diameter, _RATE_GRAY, "?")


def _price_prefix(ticker: str) -> str:
    """Symbol/abbreviation to render before the price number."""
    t = (ticker or "").upper()
    if t in _FIAT_SYMBOLS:
        return _FIAT_SYMBOLS[t]
    if _is_dollar_pegged(t):
        return "$"
    return t  # e.g. "BTC", "ETH", "DOGS"


def _render_glyph_at_height(
    glyph: str,
    *,
    target_h_px: int,
    color: tuple[int, int, int],
) -> Image.Image | None:
    """
    Render `glyph` to its own RGBA layer, trim to ink bounds, then resize so the
    ink height = `target_h_px`. Makes $/€/₴/£/etc. all line up at the same
    visual height irrespective of per-glyph proportions in the font.
    """
    if not glyph:
        return None
    # Render large to allow clean downsampling.
    big = max(target_h_px * 2, 100)
    font = _pick_font(glyph, big, weight="bold")
    canvas = Image.new("RGBA", (big * 3, big * 3), (0, 0, 0, 0))
    cd = ImageDraw.Draw(canvas)
    cd.text((big, big), glyph, font=font, fill=color, anchor="lt")
    ink = canvas.getbbox()
    if not ink:
        return None
    cropped = canvas.crop(ink)
    if cropped.height == 0:
        return None
    scale = target_h_px / cropped.height
    new_w = max(1, int(cropped.width * scale))
    return cropped.resize((new_w, target_h_px), Image.LANCZOS)


# CMC-style chart colours.
_CHART_GREEN = (35, 180, 110)        # line + fill above baseline
_CHART_RED = (234, 57, 67)           # line + fill below baseline


def _split_polyline_at(
    points: list[tuple[float, float]], baseline_y: float
) -> tuple[list[list[tuple[float, float]]], list[list[tuple[float, float]]]]:
    """
    Split `points` (a polyline) into segments above and below `baseline_y`.
    At each baseline crossing the segment is closed at the interpolated point and
    a new segment is started at that same point. Lower y == higher price.

    Returns (above_segments, below_segments).
    """
    above: list[list[tuple[float, float]]] = []
    below: list[list[tuple[float, float]]] = []
    if not points:
        return above, below

    current_above = points[0][1] <= baseline_y
    current_seg: list[tuple[float, float]] = [points[0]]

    for i in range(1, len(points)):
        prev = current_seg[-1]
        curr = points[i]
        curr_above = curr[1] <= baseline_y
        if curr_above == current_above:
            current_seg.append(curr)
            continue
        # Crossing — interpolate intersection with baseline.
        dy = curr[1] - prev[1]
        t = 0.0 if abs(dy) < 1e-9 else (baseline_y - prev[1]) / dy
        mid = (prev[0] + t * (curr[0] - prev[0]), baseline_y)
        current_seg.append(mid)
        (above if current_above else below).append(current_seg)
        current_seg = [mid, curr]
        current_above = curr_above

    (above if current_above else below).append(current_seg)
    return above, below


def _fill_segment_with_vertical_gradient(
    img: Image.Image,
    segment: list[tuple[float, float]],
    baseline_y: float,
    *,
    color: tuple[int, int, int],
    line_alpha: int = 26,   # ~10% opacity at the line, fading to 0 at baseline
) -> None:
    """
    Fill the area between `segment` (polyline) and `baseline_y`. The gradient is
    always strongest next to the LINE (the segment polyline) and fades to 0 at
    the baseline. Works regardless of whether the segment is above or below the
    baseline.
    """
    if len(segment) < 2:
        return
    W, H = img.size
    seg_ys = [y for _, y in segment]
    seg_min = min(seg_ys)
    seg_max = max(seg_ys)
    above = seg_min <= baseline_y and seg_max <= baseline_y
    below = seg_min >= baseline_y and seg_max >= baseline_y

    # Determine where the line edge of the area sits and where the baseline edge sits.
    if above:
        # Area between seg (top) and baseline (bottom). Line at seg_min y, baseline at baseline_y.
        line_y = seg_min
        base_y = baseline_y
    elif below:
        # Area between baseline (top) and seg (bottom). Line at seg_max y, baseline at baseline_y.
        line_y = seg_max
        base_y = baseline_y
    else:
        # Mixed (shouldn't happen if caller split correctly) — pick the farthest from baseline.
        line_y = seg_min if abs(seg_min - baseline_y) > abs(seg_max - baseline_y) else seg_max
        base_y = baseline_y

    if abs(line_y - base_y) < 1:
        return

    grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    span = abs(line_y - base_y)
    lo_y = int(min(line_y, base_y))
    hi_y = int(max(line_y, base_y))
    for y in range(lo_y, hi_y + 1):
        # t=0 at the line, t=1 at the baseline → alpha = line_alpha at line, 0 at baseline.
        t = abs(y - line_y) / span
        alpha = max(0, min(255, int(line_alpha * (1.0 - t))))
        gd.line([(0, y), (W, y)], fill=(*color, alpha))

    mask = Image.new("L", (W, H), 0)
    poly = list(segment) + [(segment[-1][0], baseline_y), (segment[0][0], baseline_y)]
    ImageDraw.Draw(mask).polygon(poly, fill=255)

    r, g, b, a = grad.split()
    grad_clipped = Image.merge("RGBA", (r, g, b, ImageChops.multiply(a, mask)))
    img.alpha_composite(grad_clipped)


def render_rate_card(card: RateCard) -> bytes:
    """
    1:1 with Yona.svg (1600×1000, card 1400×800 at (100,100,rx=120)).
    Static positions and colours are taken straight from the export. Renders at
    2× supersampling then downsamples with LANCZOS for crisp icons / lines.
    """
    SS = 1  # без суперсэмплинга (×1) — рендер сразу в целевом размере, ради скорости
    s = lambda v: int(round(v * SS))   # noqa: E731  scale helper

    W, H = _RATE_W * SS, _RATE_H * SS

    bg_top, bg_bot, pct_color, flame_color = _theme_for(card.change_pct)

    # --- 1. Background gradient + watermark layer ---
    bg = _vertical_gradient(W, H, bg_top, bg_bot).convert("RGBA")
    bg.alpha_composite(_watermark_layer(W, H))

    # --- 2. Card drop shadow (SVG: dy=4 stdDev=12.5 alpha=0.1) ---
    shadow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow_layer).rounded_rectangle(
        (s(_RATE_CARD_X), s(_RATE_CARD_Y + 4),
         s(_RATE_CARD_X + _RATE_CARD_W), s(_RATE_CARD_Y + _RATE_CARD_H + 4)),
        radius=s(_RATE_CARD_R),
        fill=(0, 0, 0, int(0.10 * 255)),
    )
    shadow_layer = shadow_layer.filter(ImageFilter.BoxBlur(12.5 * SS))
    bg.alpha_composite(shadow_layer)

    # --- 3. White rounded card ---
    card_rect = (
        s(_RATE_CARD_X), s(_RATE_CARD_Y),
        s(_RATE_CARD_X + _RATE_CARD_W) - 1, s(_RATE_CARD_Y + _RATE_CARD_H) - 1,
    )
    ImageDraw.Draw(bg).rounded_rectangle(card_rect, radius=s(_RATE_CARD_R), fill=(255, 255, 255, 255))

    img = bg

    # --- 4. Top row icons — dynamic per ticker. Crypto coloured, fiat gray. ---
    base_icon = _coin_badge_for(card.base, s(90))
    quote_icon = _coin_badge_for(card.quote, s(90))
    img.alpha_composite(base_icon, (s(175), s(175)))
    img.alpha_composite(quote_icon, (s(235), s(175)))

    # --- 5. Title — "TON / USD". TON and USD at 30% black; only the / at 20%. ---
    base_text = display_ticker(card.base.upper())
    quote_text = display_ticker(card.quote.upper())
    title_font = _font(s(80), weight="bold")
    title_x = s(346)
    title_y = s(176)
    title_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    tdrw = ImageDraw.Draw(title_layer)
    fill_30 = (0, 0, 0, int(0.30 * 255))    # back to original 30%
    fill_20 = (0, 0, 0, int(0.20 * 255))    # only the slash uses 20%
    # "TON"
    tdrw.text((title_x, title_y), base_text, font=title_font, fill=fill_30, anchor="lt")
    ton_w = tdrw.textbbox((title_x, title_y), base_text, font=title_font, anchor="lt")[2] - title_x
    # " / " — leading + trailing space stay attached to the slash; renders 20%.
    slash_text = " / "
    slash_x = title_x + ton_w
    tdrw.text((slash_x, title_y), slash_text, font=title_font, fill=fill_20, anchor="lt")
    slash_w = tdrw.textbbox((slash_x, title_y), slash_text, font=title_font, anchor="lt")[2] - slash_x
    # "USD"
    usd_x = slash_x + slash_w
    tdrw.text((usd_x, title_y), quote_text, font=title_font, fill=fill_30, anchor="lt")
    img.alpha_composite(title_layer)

    # --- 6. "▲/▼ X%" right-aligned. Fire only when growth > 25%. ---
    # Trailing zeros stripped: "8.00%" → "8%", "8.10%" → "8.1%". Стрелку
    # направления рисуем полигоном (юникод-треугольник во шрифте не всегда есть).
    _pct_num = f"{abs(card.change_pct):.2f}"
    if "." in _pct_num:
        _pct_num = _pct_num.rstrip("0").rstrip(".")
    pct_text = f"{_pct_num}%"
    pct_font = _font(s(80), weight="bold")
    show_fire = card.change_pct > 25.0
    right_edge = s(1425)
    flame_h_logical = 72
    flame_w_logical = int(flame_h_logical * (_SVG_FIRE_VIEWBOX[0] / _SVG_FIRE_VIEWBOX[1]))
    if show_fire:
        flame_x = right_edge - s(flame_w_logical)
        flame_y = s(184)
        _draw_svg_paths(
            img, _SVG_FIRE_PATH,
            fill=flame_color,
            at=(flame_x, flame_y),
            scale=s(flame_h_logical) / _SVG_FIRE_VIEWBOX[1],
        )
        pct_right_x = flame_x - s(20)
    else:
        pct_right_x = right_edge

    drw = ImageDraw.Draw(img)
    pct_y = s(176)
    pbbox = drw.textbbox((0, 0), pct_text, font=pct_font)
    pct_w = pbbox[2] - pbbox[0]
    num_x = pct_right_x - pct_w
    drw.text((num_x, pct_y), pct_text, font=pct_font, fill=pct_color)
    # Стрелка-треугольник слева от процента (▲ рост / ▼ падение), цвет = pct_color.
    tw = s(44)
    th = s(46)
    gap = s(22)
    tri_cy = pct_y + (pbbox[1] + pbbox[3]) / 2
    tri_r = num_x - gap
    tri_l = tri_r - tw
    tri_mx = (tri_l + tri_r) / 2
    if card.change_pct >= 0:
        tri_pts = [(tri_l, tri_cy + th / 2), (tri_r, tri_cy + th / 2), (tri_mx, tri_cy - th / 2)]
    else:
        tri_pts = [(tri_l, tri_cy - th / 2), (tri_r, tri_cy - th / 2), (tri_mx, tri_cy + th / 2)]
    drw.polygon(tri_pts, fill=pct_color)

    # --- 7. Big currency-prefix then price number ---
    # Render every prefix the same way (font → trim → scale to a target visual
    # height) so $/€/£/¥/₽/₴/etc. line up at the same physical size.
    prefix = _price_prefix(card.quote)
    prefix_x_logical = 175
    prefix_y_top_logical = 307
    target_prefix_h_logical = 129          # match the original SVG dollar ink-height
    drw = ImageDraw.Draw(img)

    prefix_layer = _render_glyph_at_height(
        prefix,
        target_h_px=s(target_prefix_h_logical),
        color=_RATE_DOLLAR_INK,
    )
    if prefix_layer is not None:
        img.alpha_composite(prefix_layer, (s(prefix_x_logical), s(prefix_y_top_logical)))
        prefix_w = prefix_layer.width
    else:
        prefix_w = 0

    # The price number itself — adaptive format so micro-prices keep precision.
    # Trailing zeros are stripped: "1.90" → "1.9", "1.00" → "1".
    price_font = _font(s(160), weight="bold")
    if abs(card.price) >= 1:
        # Реальная точность до 6 знаков (как в тексте), без добивки нулями.
        price_str = f"{card.price:,.6f}"
        if "." in price_str:
            price_str = price_str.rstrip("0").rstrip(".")
    elif abs(card.price) >= 0.0001:
        price_str = f"{card.price:.4g}"      # e.g. "0.0003"
    else:
        price_str = f"{card.price:.2e}"      # tiny values → scientific notation
    pbbox = drw.textbbox((0, 0), price_str, font=price_font)
    price_text_y = s(prefix_y_top_logical) - pbbox[1]
    price_text_x = s(prefix_x_logical) + prefix_w + s(22)
    drw.text((price_text_x, price_text_y), price_str, font=price_font, fill=_RATE_INK)

    # --- 8. Chart area ---
    chart_left = s(175)
    chart_top = s(495)
    chart_bottom = s(775)

    history = list(card.history) if len(card.history) >= 2 else [card.price] * 8
    lo, hi = min(history), max(history)
    if hi - lo < 1e-9:
        hi = lo + 1.0
    mid = (lo + hi) / 2
    entry_price = history[0]  # CMC-style baseline = first sample of the window

    # Right-axis labels are computed first so chart_right can shrink to fit wide
    # numbers (BTC-style "117,532"). This way the chart line never overlaps them.
    def _fmt_axis(v: float) -> str:
        if abs(v) >= 1000:
            return f"{v:,.0f}"
        if abs(v) >= 1:
            return f"{v:.2f}"
        # Sub-dollar prices: 4 significant digits.
        return f"{v:.4g}"

    axis_texts = (_fmt_axis(hi), _fmt_axis(mid), _fmt_axis(lo))
    label_font = _font(s(36), weight="medium")
    max_label_w = max(
        drw.textbbox((0, 0), text, font=label_font)[2] for text in axis_texts
    )
    label_right_x = s(1450)
    chart_right = label_right_x - max_label_w - s(24)

    cw = chart_right - chart_left
    ch = chart_bottom - chart_top
    pts = [
        (
            chart_left + (i / (len(history) - 1)) * cw,
            chart_bottom - ((p - lo) / (hi - lo)) * ch,
        )
        for i, p in enumerate(history)
    ]
    smooth = list(pts)  # raw — no Catmull-Rom smoothing

    # 3 dashed grid lines, evenly distributed across the new chart band.
    grid_ys = (chart_top, (chart_top + chart_bottom) // 2, chart_bottom)
    for y in grid_ys:
        _dashed_hline(img, chart_left, chart_right, y,
                      (0, 0, 0), alpha=int(_RATE_GRID_OPACITY * 255),
                      dash=s(12), gap=s(10), width=s(3))

    # Split + colour the line per CMC style.
    baseline_y = chart_bottom - ((entry_price - lo) / (hi - lo)) * ch
    above_segs, below_segs = _split_polyline_at(smooth, baseline_y)

    fill_line_alpha = int(0.20 * 255)   # 20% near the line, fades to 0 at baseline
    for seg in above_segs:
        _fill_segment_with_vertical_gradient(
            img, seg, baseline_y, color=_CHART_GREEN, line_alpha=fill_line_alpha
        )
    for seg in below_segs:
        _fill_segment_with_vertical_gradient(
            img, seg, baseline_y, color=_CHART_RED, line_alpha=fill_line_alpha
        )

    line_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ld = ImageDraw.Draw(line_layer)
    for seg in above_segs:
        ld.line([(int(x), int(y)) for x, y in seg],
                fill=(*_CHART_GREEN, 255), width=s(5), joint="curve")
    for seg in below_segs:
        ld.line([(int(x), int(y)) for x, y in seg],
                fill=(*_CHART_RED, 255), width=s(5), joint="curve")
    img.alpha_composite(line_layer)

    # --- 9. Right-side price labels (right-aligned, vertically centred on grid) ---
    label_color = _CHART_GREEN if card.change_pct >= 0 else _CHART_RED
    for text, y in zip(axis_texts, grid_ys):
        drw.text((label_right_x, y), text, font=label_font, fill=label_color, anchor="rm")

    # --- 10. Bottom date labels — anchored so leftmost/rightmost don't spill ---
    labels = card.date_labels or []
    if labels:
        date_font = _font(s(34), weight="bold")
        ly = s(820)
        if len(labels) == 1:
            drw.text((chart_left + (chart_right - chart_left) // 2, ly),
                     labels[0], font=date_font, fill=_RATE_GRAY, anchor="mt")
        else:
            for i, lbl in enumerate(labels):
                x = int(chart_left + i * (chart_right - chart_left) / (len(labels) - 1))
                if i == 0:
                    anchor = "lt"           # left-edge aligned with chart_left
                elif i == len(labels) - 1:
                    anchor = "rt"           # right-edge aligned with chart_right
                else:
                    anchor = "mt"           # centred
                drw.text((x, ly), lbl, font=date_font, fill=_RATE_GRAY, anchor=anchor)

    # --- 11. Downsample to target size for crisp output ---
    if SS != 1:
        img = img.resize((_RATE_W, _RATE_H), Image.BICUBIC)

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", compress_level=1)
    return out.getvalue()


def render_rate_card_to_disk(card: RateCard) -> Path:
    safe = card.cache_key().replace("|", "_").replace(",", "-")[:160]
    path = Path("cards") / f"rate_{safe}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(render_rate_card(card))
    return path


# ---------------------------------------------------------------------------
# Conversion card — when user enters a specific amount (e.g. "240 USD UAH")
# Mirror of Yona.svg (1600×1000 with white 1400×800 card on dark gradient).
# Layout:
#   top row    — base badge + base ticker label + input amount (right)
#   middle     — gray "↗↙" icon flanked by dividers
#   bottom row — quote badge + quote ticker label + converted amount (right)
# ---------------------------------------------------------------------------

# Center "arrow" icon: two diagonal arrows (↗ and ↙). Path lifted verbatim from
# the SVG (viewbox ≈ 56×56). Drawn inside the 132×132 gray circle.
_SVG_CONV_ARROW_VIEWBOX = (60, 60)
_SVG_CONV_ARROW_PATH = (
    "M53.012 20.005C54.668 20.006 56.012 21.349 56.012 23.005V40.509"
    "C56.012 42.166 54.668 43.509 53.012 43.509C51.355 43.509 50.012 42.166 50.012 40.509"
    "V30.248L25.126 55.134C23.954 56.305 22.055 56.305 20.884 55.134"
    "C19.712 53.963 19.712 52.063 20.884 50.891L45.769 26.005H35.508"
    "C33.851 26.005 32.508 24.662 32.508 23.005C32.508 21.349 33.851 20.005 35.508 20.005H53.012Z"
    "M30.886 0.878C32.057 -0.293 33.956 -0.293 35.128 0.878"
    "C36.299 2.05 36.299 3.95 35.128 5.122L10.243 30.007H20.504"
    "C22.161 30.007 23.504 31.351 23.504 33.007C23.504 34.664 22.161 36.007 20.504 36.007H3"
    "C1.343 36.007 0 34.664 0 33.007V15.503"
    "C0 13.847 1.343 12.504 3 12.504C4.657 12.504 6 13.847 6 15.503V25.765L30.886 0.878Z"
)

_CONV_BG_TOP = _RATE_DARK_TOP        # #02C7F2
_CONV_BG_BOT = _RATE_DARK_BOT        # #007AFF
_CONV_DIVIDER = (235, 235, 235)      # #EBEBEB
_CONV_ARROW_INK = (0, 0, 0)          # черный с alpha 0.7
_CONV_TEXT = (0, 0, 0)               # цифры и тикеры — черный


@dataclass
class ConversionCard:
    base: str
    quote: str
    base_amount_str: str   # уже отформатированная строка, например "240" или "1 000 000"
    quote_amount_str: str  # та же что бот пишет в текстовом сообщении

    def cache_key(self) -> str:
        return f"conv|{self.base}|{self.quote}|{self.base_amount_str}|{self.quote_amount_str}"


def _fit_amount_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    max_width: int,
    max_size_px: int,
    min_size_px: int,
) -> ImageFont.FreeTypeFont:
    """
    Подбирает максимальный bold-шрифт такого размера (в пикселях),
    чтобы текст влез в `max_width`. Если даже min_size не помещается —
    возвращает min_size_px (текст обрежется визуально, что лучше наезжания).
    """
    lo, hi = min_size_px, max_size_px
    best = _font(min_size_px, weight="bold")
    while lo <= hi:
        mid = (lo + hi) // 2
        font = _font(mid, weight="bold")
        w = draw.textbbox((0, 0), text, font=font)[2]
        if w <= max_width:
            best = font
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def render_conversion_card(card: ConversionCard) -> bytes:
    """
    Рендерит карточку конвертации по дизайну Yona.svg.
    1600×1000, тёмный фон, белый блок 1400×800 (rx=90) внутри.
    """
    SS = 1
    s = lambda v: int(round(v * SS))     # noqa: E731

    W, H = _RATE_W * SS, _RATE_H * SS

    # --- 1. Тёмный градиентный фон + watermark (тот же что у rate card) ---
    bg = _vertical_gradient(W, H, _CONV_BG_TOP, _CONV_BG_BOT).convert("RGBA")
    bg.alpha_composite(_watermark_layer(W, H))

    # --- 2. Тень белой карточки ---
    shadow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow_layer).rounded_rectangle(
        (s(_RATE_CARD_X), s(_RATE_CARD_Y + 4),
         s(_RATE_CARD_X + _RATE_CARD_W), s(_RATE_CARD_Y + _RATE_CARD_H + 4)),
        radius=s(_RATE_CARD_R),
        fill=(0, 0, 0, int(0.10 * 255)),
    )
    shadow_layer = shadow_layer.filter(ImageFilter.BoxBlur(12.5 * SS))
    bg.alpha_composite(shadow_layer)

    # --- 3. Белая карточка ---
    card_rect = (
        s(_RATE_CARD_X), s(_RATE_CARD_Y),
        s(_RATE_CARD_X + _RATE_CARD_W) - 1, s(_RATE_CARD_Y + _RATE_CARD_H) - 1,
    )
    ImageDraw.Draw(bg).rounded_rectangle(card_rect, radius=s(_RATE_CARD_R),
                                        fill=(255, 255, 255, 255))
    img = bg
    drw = ImageDraw.Draw(img)

    # --- 4. Верхний ряд: бейдж base + тикер + сумма (всё центрировано по Y бейджа) ---
    BADGE_SIZE = 160
    base_badge_y = 206
    base_center_y = base_badge_y + BADGE_SIZE // 2   # = 286

    base_badge = _coin_badge_for(card.base, s(BADGE_SIZE))
    img.alpha_composite(base_badge, (s(200), s(base_badge_y)))

    ticker_font = _font(s(90), weight="bold")

    base_ticker = display_ticker(card.base.upper())
    ticker_left_x = 400
    drw.text((s(ticker_left_x), s(base_center_y)), base_ticker,
             font=ticker_font, fill=_CONV_TEXT, anchor="lm")

    # Считаем где заканчивается тикер, чтобы амоунт не наехал.
    ticker_bbox = drw.textbbox(
        (s(ticker_left_x), s(base_center_y)), base_ticker,
        font=ticker_font, anchor="lm",
    )
    base_ticker_right = ticker_bbox[2]

    base_amount_str = card.base_amount_str
    amount_font_base = _fit_amount_font(
        drw, base_amount_str,
        max_width=s(1400) - base_ticker_right - s(40),  # 40px зазор
        max_size_px=s(100), min_size_px=s(28),
    )
    drw.text((s(1400), s(base_center_y)), base_amount_str,
             font=amount_font_base, fill=_CONV_TEXT, anchor="rm")

    # --- 5. Разделители и центральный круг с иконкой ---
    DIVIDER_Y = 500
    DIVIDER_COLOR = _CONV_DIVIDER
    drw.line([(s(200), s(DIVIDER_Y)), (s(704), s(DIVIDER_Y))],
             fill=DIVIDER_COLOR, width=s(4))
    drw.line([(s(896), s(DIVIDER_Y)), (s(1400), s(DIVIDER_Y))],
             fill=DIVIDER_COLOR, width=s(4))

    CIRCLE_SIZE = 132
    circle_x = 800 - CIRCLE_SIZE // 2     # = 734
    circle_y = DIVIDER_Y - CIRCLE_SIZE // 2  # = 434
    drw.ellipse(
        (s(circle_x), s(circle_y),
         s(circle_x + CIRCLE_SIZE) - 1, s(circle_y + CIRCLE_SIZE) - 1),
        fill=DIVIDER_COLOR,
    )

    # Иконка стрелок (↗ + ↙) внутри круга
    arrow_size = 60
    vw, vh = _SVG_CONV_ARROW_VIEWBOX
    scale = s(arrow_size) / max(vw, vh)
    arrow_x = s(circle_x + (CIRCLE_SIZE - arrow_size) / 2)
    arrow_y = s(circle_y + (CIRCLE_SIZE - arrow_size) / 2)
    _draw_svg_paths(
        img, _SVG_CONV_ARROW_PATH,
        fill=_CONV_ARROW_INK, alpha=int(0.7 * 255),
        at=(arrow_x, arrow_y),
        scale=scale,
    )

    # --- 6. Нижний ряд: бейдж quote + тикер + сумма (всё центрировано по Y бейджа) ---
    quote_badge_y = 634
    quote_center_y = quote_badge_y + BADGE_SIZE // 2   # = 714

    quote_badge = _coin_badge_for(card.quote, s(BADGE_SIZE))
    img.alpha_composite(quote_badge, (s(200), s(quote_badge_y)))

    quote_ticker = display_ticker(card.quote.upper())
    drw.text((s(ticker_left_x), s(quote_center_y)), quote_ticker,
             font=ticker_font, fill=_CONV_TEXT, anchor="lm")

    quote_ticker_bbox = drw.textbbox(
        (s(ticker_left_x), s(quote_center_y)), quote_ticker,
        font=ticker_font, anchor="lm",
    )
    quote_ticker_right = quote_ticker_bbox[2]

    quote_amount_str = card.quote_amount_str
    amount_font_quote = _fit_amount_font(
        drw, quote_amount_str,
        max_width=s(1400) - quote_ticker_right - s(40),
        max_size_px=s(100), min_size_px=s(28),
    )
    drw.text((s(1400), s(quote_center_y)), quote_amount_str,
             font=amount_font_quote, fill=_CONV_TEXT, anchor="rm")

    # --- 7. Downsample ---
    if SS != 1:
        img = img.resize((_RATE_W, _RATE_H), Image.BICUBIC)

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", compress_level=1)
    return out.getvalue()


def render_conversion_card_to_disk(card: ConversionCard) -> Path:
    safe = card.cache_key().replace("|", "_").replace(".", "-")[:160]
    path = Path("cards") / f"conv_{safe}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(render_conversion_card(card))
    return path


# ---------------------------------------------------------------------------
# Profile card (Профиль / P&L / Структура) — same outer template as rate card:
# vertical gradient + watermarks + 1400×800 white rounded card; inner content
# is mode-specific (text + sparkline / pie) and dynamic.
# ---------------------------------------------------------------------------

@dataclass
class ProfileCardData:
    mode: str                  # "balance" | "pnl" | "structure"
    name: str                  # отображаемое имя/ник
    balance_str: str           # "12 345.67"
    ccy: str                   # "UAH" / "USD" / …
    delta_pct: float | None    # дельта за период, в процентах
    period_label: str          # "7 дней" и т.п.
    stables_pct: int
    ton_pct: int
    other_pct: int
    sparkline: list[float] = field(default_factory=list)
    avatar_path: str | None = None
    date_labels: list[str] = field(default_factory=list)


# Колор-палитра для столбцов Structure (под Figma-эталон).
_STRUCT_BAR_COLORS = {
    "stables": (252, 159, 24),   # оранжевый
    "ton":     (8, 158, 235),    # голубой
    "other":   (52, 199, 89),    # зелёный
}


def render_profile_card(card: ProfileCardData) -> bytes:
    """
    Три разных layout'а под Figma-эталон:
      • balance   — аватар + ник | + X% 🔥 | $ price | smooth chart | dates
      • pnl       — аватар + ник | P&L | chart | $ axis labels | dates
      • structure — аватар + ник | Structure | большие цветные столбцы + legend

    Тёмный фон для ВСЕХ модов (как в SVG-эталоне).
    """
    SS = 1
    s = lambda v: int(round(v * SS))   # noqa: E731
    W, H = _RATE_W * SS, _RATE_H * SS

    # Всегда тёмный фон.
    bg_top, bg_bot = _RATE_DARK_TOP, _RATE_DARK_BOT
    bg = _vertical_gradient(W, H, bg_top, bg_bot).convert("RGBA")
    bg.alpha_composite(_watermark_layer(W, H))

    # Тень + белая карточка.
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (s(_RATE_CARD_X), s(_RATE_CARD_Y + 4),
         s(_RATE_CARD_X + _RATE_CARD_W), s(_RATE_CARD_Y + _RATE_CARD_H + 4)),
        radius=s(_RATE_CARD_R), fill=(0, 0, 0, int(0.10 * 255)),
    )
    shadow = shadow.filter(ImageFilter.BoxBlur(12.5 * SS))
    bg.alpha_composite(shadow)
    ImageDraw.Draw(bg).rounded_rectangle(
        (s(_RATE_CARD_X), s(_RATE_CARD_Y),
         s(_RATE_CARD_X + _RATE_CARD_W) - 1, s(_RATE_CARD_Y + _RATE_CARD_H) - 1),
        radius=s(_RATE_CARD_R), fill=(255, 255, 255, 255),
    )
    img = bg

    # ============ Верхний ряд: аватар + ник (общий для всех модов) ============
    _profile_top_row(img, s=s, card=card)

    # ============ Контент по моду ============
    if card.mode == "structure":
        _profile_render_structure(img, s=s, card=card)
    elif card.mode == "pnl":
        _profile_render_pnl(img, s=s, card=card)
    else:
        _profile_render_balance(img, s=s, card=card)

    out = img.resize((_RATE_W, _RATE_H), Image.BICUBIC)
    buf = io.BytesIO()
    out.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def _load_avatar_circle(avatar_path, diameter: int) -> Image.Image:
    """Кружок-аватарка. Если файла нет — серый кружок с '?'."""
    from pathlib import Path as _P
    if not avatar_path or not _P(str(avatar_path)).exists():
        return _coin_with_glyph(diameter, _RATE_GRAY, "?")
    try:
        src = Image.open(avatar_path).convert("RGBA")
    except Exception:
        return _coin_with_glyph(diameter, _RATE_GRAY, "?")
    w, h = src.size
    side = min(w, h)
    src = src.crop(((w - side) // 2, (h - side) // 2,
                    (w - side) // 2 + side, (h - side) // 2 + side))
    src = src.resize((diameter, diameter), Image.LANCZOS)
    mask = Image.new("L", (diameter, diameter), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, diameter - 1, diameter - 1), fill=255)
    out = Image.new("RGBA", (diameter, diameter), (0, 0, 0, 0))
    out.paste(src, (0, 0), mask)
    return out


def _profile_top_row(img, *, s, card: ProfileCardData) -> None:
    """Верхний ряд: круглый аватар + ник слева, mode-specific метка справа."""
    avatar_d = s(110)
    avatar_x, avatar_y = s(175), s(165)
    avatar = _load_avatar_circle(card.avatar_path, avatar_d)
    img.alpha_composite(avatar, (avatar_x, avatar_y))

    drw = ImageDraw.Draw(img)
    title_font = _font(s(90), weight="bold")
    center_y = avatar_y + avatar_d // 2
    # Ник
    drw.text(
        (avatar_x + avatar_d + s(24), center_y),
        card.name, font=title_font,
        fill=(0, 0, 0, int(0.30 * 255)), anchor="lm",
    )

    # Метка справа: + X% 🔥  /  P&L  /  Structure
    right_edge = s(1425)
    right_font = _font(s(80), weight="bold")
    if card.mode == "balance":
        # Если истории нет — показываем 0.00% серым, не скрываем поле.
        pct = card.delta_pct if card.delta_pct is not None else 0.0
        sign = "+ " if pct >= 0 else "- "
        text = f"{sign}{abs(pct):.2f}%"
        if card.delta_pct is None:
            color = _RATE_GRAY
        else:
            color = _RATE_GREEN if pct >= 0 else (234, 57, 67)
        show_fire = pct > 25.0
        if show_fire:
            fire_h = s(80)
            fire = _render_glyph_at_height("🔥", target_h_px=fire_h, color=_RATE_FIRE)
            if fire is not None:
                fire_x = right_edge - fire.width
                fire_y = center_y - fire.height // 2
                img.alpha_composite(fire, (fire_x, fire_y))
                right_edge = fire_x - s(24)
        drw.text((right_edge, center_y), text, font=right_font, fill=color, anchor="rm")
    elif card.mode == "pnl":
        drw.text((right_edge, center_y), "P&L", font=right_font, fill=_RATE_GRAY, anchor="rm")
    elif card.mode == "structure":
        drw.text((right_edge, center_y), "Structure", font=right_font, fill=_RATE_GRAY, anchor="rm")


def _profile_render_balance(img, *, s, card: ProfileCardData) -> None:
    """Layout Balance: префикс валюты + сумма + smooth кривая внизу."""
    drw = ImageDraw.Draw(img)

    # Префикс валюты (символ) — серый, поменьше; число — чёрное, огромное.
    prefix_map = {
        "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "UAH": "₴",
        "RUB": "₽", "KZT": "₸", "TRY": "₺", "INR": "₹",
    }
    prefix = prefix_map.get(card.ccy.upper(), card.ccy.upper())
    prefix_x, prefix_y_top = s(175), s(307)
    prefix_layer = _render_glyph_at_height(prefix, target_h_px=s(129), color=_RATE_DOLLAR_INK)
    if prefix_layer is not None:
        img.alpha_composite(prefix_layer, (prefix_x, prefix_y_top))
        prefix_w = prefix_layer.width
    else:
        prefix_w = 0

    price_font = _font(s(160), weight="bold")
    pbbox = drw.textbbox((0, 0), card.balance_str, font=price_font)
    drw.text(
        (prefix_x + prefix_w + s(22), prefix_y_top - pbbox[1]),
        card.balance_str, font=price_font, fill=_RATE_INK,
    )

    # График внизу.
    _profile_draw_chart(
        img, s=s, values=card.sparkline, labels=card.date_labels,
        with_axis=False, mode_color_positive=True,
    )


def _profile_render_pnl(img, *, s, card: ProfileCardData) -> None:
    """Layout P&L: чарт с $ метками справа (–30..+30) и датами снизу.
    Если данных нет / плоско — рисуем только пунктирную сетку и метки."""
    # Графику оставляем зазор от $-меток справа (как в rate-card).
    chart_left, chart_right = s(195), s(1265)
    chart_top, chart_bottom = s(310), s(770)
    drw = ImageDraw.Draw(img)

    values = list(card.sparkline)
    has_any = len(values) >= 2
    if not has_any:
        # Совсем пустой набор — не было реконструкции; не рисуем линию.
        values = []

    # Симметричная шкала вокруг 0. Плоский набор (все нули) — рисуем линию
    # ровно по нулю, чтобы юзер видел «нет изменений», а не пустоту.
    if values:
        span = max(abs(min(values)), abs(max(values)), 1.0) * 1.1
    else:
        span = 30.0
    hi, lo = span, -span

    # 7 grid lines.
    grid_count = 7
    grid_rows = [chart_top + i * (chart_bottom - chart_top) // (grid_count - 1) for i in range(grid_count)]
    for y in grid_rows:
        _dashed_hline(img, chart_left, chart_right, y, (0, 0, 0),
                      alpha=int(0.05 * 255), dash=s(12), gap=s(10), width=s(3))

    cw = chart_right - chart_left
    ch = chart_bottom - chart_top
    if values:
        pts = [
            (chart_left + (i / max(1, len(values) - 1)) * cw,
             chart_bottom - ((v - lo) / (hi - lo)) * ch)
            for i, v in enumerate(values)
        ]
        baseline_y = chart_bottom - ((0 - lo) / (hi - lo)) * ch

        above_segs, below_segs = _split_polyline_at(pts, baseline_y)
        fill_alpha = int(0.20 * 255)
        for seg in above_segs:
            _fill_segment_with_vertical_gradient(img, seg, baseline_y, color=_CHART_GREEN, line_alpha=fill_alpha)
        for seg in below_segs:
            _fill_segment_with_vertical_gradient(img, seg, baseline_y, color=_CHART_RED, line_alpha=fill_alpha)

        line_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ld = ImageDraw.Draw(line_layer)
        for seg in above_segs:
            ld.line([(int(x), int(y)) for x, y in seg], fill=(*_CHART_GREEN, 255), width=s(5), joint="curve")
        for seg in below_segs:
            ld.line([(int(x), int(y)) for x, y in seg], fill=(*_CHART_RED, 255), width=s(5), joint="curve")
        img.alpha_composite(line_layer)

    # $ метки справа.
    label_font = _font(s(36), weight="medium")
    label_x = s(1410)
    for i, y in enumerate(grid_rows):
        v = hi - i * (hi - lo) / (grid_count - 1)
        if abs(v) < 1e-6:
            text, color = "$0", _RATE_GRAY
        else:
            sign = "+" if v > 0 else "-"
            text = f"${sign}{abs(v):.0f}"
            color = _CHART_GREEN if v > 0 else _CHART_RED
        drw.text((label_x, y), text, font=label_font, fill=color, anchor="rm")

    _profile_draw_dates(img, s=s, labels=card.date_labels,
                        left=chart_left, right=chart_right)


def _profile_render_structure(img, *, s, card: ProfileCardData) -> None:
    """Layout Structure: цветные столбцы только для ненулевых долей + легенда."""
    drw = ImageDraw.Draw(img)

    # Только ненулевые сектора — нулевые НЕ рисуем, но в легенде показываем все.
    all_pairs = [
        ("Stablecoins", card.stables_pct, _STRUCT_BAR_COLORS["stables"]),
        (display_ticker("TON"), card.ton_pct, _STRUCT_BAR_COLORS["ton"]),
        ("Other",       card.other_pct,   _STRUCT_BAR_COLORS["other"]),
    ]
    bars = [(lbl, p, c) for (lbl, p, c) in all_pairs if p > 0]
    total = sum(p for _, p, _ in bars) or 1

    # Чуть растянули по краям ближе к белой карте.
    bars_left = s(165)
    bars_right = s(1435)
    bars_top, bars_bottom = s(330), s(740)
    gap = s(14)
    n = max(1, len(bars))
    bars_total_w = (bars_right - bars_left) - gap * (n - 1)
    radius = s(40)

    pct_font = _font(s(80), weight="bold")
    x = bars_left
    for _label, pct, color in bars:
        bw = max(s(30), int(bars_total_w * pct / total))
        drw.rounded_rectangle(
            (x, bars_top, x + bw - 1, bars_bottom - 1),
            radius=radius, fill=color,
        )
        text = f"{int(round(pct))}%"
        pbbox = drw.textbbox((0, 0), text, font=pct_font)
        tw = pbbox[2] - pbbox[0]
        if bw >= tw + s(30):
            cy = (bars_top + bars_bottom) // 2
            drw.text((x + bw // 2, cy), text, font=pct_font, fill=(255, 255, 255), anchor="mm")
        x += bw + gap

    # Легенда — выше чем было, чтоб не лезла за нижний край карты.
    legend_y = s(795)
    legend_font = _font(s(36), weight="bold")
    seg_w = (bars_right - bars_left) // len(all_pairs)
    for i, (label, _, color) in enumerate(all_pairs):
        cx = bars_left + seg_w * i + seg_w // 2
        dot_d = s(28)
        lbbox = drw.textbbox((0, 0), label, font=legend_font)
        lw = lbbox[2] - lbbox[0]
        block_w = dot_d + s(14) + lw
        x0 = cx - block_w // 2
        drw.ellipse((x0, legend_y, x0 + dot_d - 1, legend_y + dot_d - 1), fill=color)
        drw.text((x0 + dot_d + s(14), legend_y + dot_d // 2),
                 label, font=legend_font, fill=color, anchor="lm")


def _profile_draw_chart(
    img, *, s, values: list[float], labels: list[str],
    with_axis: bool, mode_color_positive: bool,
) -> None:
    """Smooth curve chart (для Balance) — внизу карточки, без axis-меток.
    Если данных нет или они все одинаковые — рисуем плоскую линию посередине,
    чтобы юзер видел «баланс стабилен», а не пустую карточку."""
    chart_left, chart_right = s(195), s(1405)
    chart_top, chart_bottom = s(495), s(775)

    # Совсем пусто (нет даже одной точки) — только подписи дат.
    if not values:
        _profile_draw_dates(img, s=s, labels=labels, left=chart_left, right=chart_right)
        return

    # Плоский набор — синтезируем минимальную «вибрацию», чтобы линия отрисовалась
    # ровно посередине области графика (а не уходила в edge case с lo==hi).
    flat = len(values) < 2 or len(set(round(v, 4) for v in values)) <= 1
    if flat:
        base = values[0] if values else 0.0
        values = [base, base]

    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        # Расширяем диапазон искусственно, чтобы baseline лёг ровно посередине.
        hi = lo + 1.0
        lo = lo - 1.0
    cw = chart_right - chart_left
    ch = chart_bottom - chart_top
    pts = [
        (chart_left + (i / (len(values) - 1)) * cw,
         chart_bottom - ((v - lo) / (hi - lo)) * ch)
        for i, v in enumerate(values)
    ]

    # Дашпунктирные grid lines.
    for y in (chart_top, (chart_top + chart_bottom) // 2, chart_bottom):
        _dashed_hline(img, chart_left, chart_right, y, (0, 0, 0),
                      alpha=int(0.05 * 255), dash=s(12), gap=s(10), width=s(3))

    baseline_y = chart_bottom - ((values[0] - lo) / (hi - lo)) * ch
    above_segs, below_segs = _split_polyline_at(pts, baseline_y)
    fill_alpha = int(0.20 * 255)
    for seg in above_segs:
        _fill_segment_with_vertical_gradient(img, seg, baseline_y, color=_CHART_GREEN, line_alpha=fill_alpha)
    for seg in below_segs:
        _fill_segment_with_vertical_gradient(img, seg, baseline_y, color=_CHART_RED, line_alpha=fill_alpha)

    line_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(line_layer)
    for seg in above_segs:
        ld.line([(int(x), int(y)) for x, y in seg], fill=(*_CHART_GREEN, 255), width=s(5), joint="curve")
    for seg in below_segs:
        ld.line([(int(x), int(y)) for x, y in seg], fill=(*_CHART_RED, 255), width=s(5), joint="curve")
    img.alpha_composite(line_layer)

    _profile_draw_dates(img, s=s, labels=labels, left=chart_left, right=chart_right)


def _profile_draw_dates(img, *, s, labels: list[str], left: int, right: int) -> None:
    if not labels:
        return
    drw = ImageDraw.Draw(img)
    date_font = _font(s(34), weight="bold")
    y = s(820)
    for i, lbl in enumerate(labels):
        x = int(left + i * (right - left) / max(1, len(labels) - 1))
        anchor = "lt" if i == 0 else ("rt" if i == len(labels) - 1 else "mt")
        drw.text((x, y), lbl, font=date_font, fill=_RATE_GRAY, anchor=anchor)


