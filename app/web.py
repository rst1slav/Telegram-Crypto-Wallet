"""
Веб-сервис для хостинга карточек, которые Telegram подгружает как link-preview.

Логика:
  POST /upload (multipart image=<png>, title=..., description=...)
        → сохраняет PNG на диск, возвращает {id, page_url, image_url}
  GET  /c/{id}       → HTML-страница с og:image (Telegram парсит для превью)
  GET  /i/{id}.png   → сама картинка
  GET  /health       → диагностика

Хранилище — папка на диске (по умолчанию /var/lib/moneybot-cards).
Карточки переживают рестарт сервиса.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import HTMLResponse


BASE_URL = os.getenv("CARD_BASE_URL", os.getenv("PUBLIC_BASE_URL", "")).rstrip("/")
STORAGE_DIR = Path(os.getenv("CARD_STORAGE_DIR", "/var/lib/moneybot-cards"))
UPLOAD_TOKEN = os.getenv("CARD_UPLOAD_TOKEN", "").strip()  # если задан — требуем заголовок X-Upload-Token
# Формат хранения и отдачи: png по умолчанию (Telegram рендерит крупнее).
# Можно переключить на webp через env CARD_IMAGE_FORMAT=webp.
IMAGE_FORMAT = os.getenv("CARD_IMAGE_FORMAT", "png").lower()
if IMAGE_FORMAT not in ("webp", "png"):
    IMAGE_FORMAT = "png"

STORAGE_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="MoneyBot Card Hosting")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _content_id(data: bytes) -> str:
    """
    Detereministic id из содержимого картинки (sha256 → первые 12 символов).
    Одинаковый PNG → одинаковый id → один файл на диске. Без этого каждый
    рестарт бота заново аплоадил identical-картинки (cache в RAM терялся)
    и /var/lib/moneybot-cards разбухал на тысячи дублей.
    """
    import hashlib as _hashlib
    return _hashlib.sha256(data).hexdigest()[:12]


def _meta_path(card_id: str) -> Path:
    return STORAGE_DIR / f"{card_id}.meta"


def _png_path(card_id: str) -> Path:
    """Файл картинки. Расширение выбирается по IMAGE_FORMAT."""
    return STORAGE_DIR / f"{card_id}.{IMAGE_FORMAT}"


def _find_card_image(card_id: str) -> Path | None:
    """Ищет файл карточки в любом из поддерживаемых форматов."""
    for ext in ("webp", "png"):
        p = STORAGE_DIR / f"{card_id}.{ext}"
        if p.exists():
            return p
    return None


def _media_type_for(path: Path) -> str:
    ext = path.suffix.lstrip(".").lower()
    return {"webp": "image/webp", "png": "image/png"}.get(ext, "application/octet-stream")


def _save_meta(card_id: str, title: str, description: str) -> None:
    # Простой формат: первая строка — title, вторая — description
    _meta_path(card_id).write_text(
        f"{title}\n{description}\n",
        encoding="utf-8",
    )


def _load_meta(card_id: str) -> tuple[str, str] | None:
    path = _meta_path(card_id)
    if not path.exists():
        return None
    parts = path.read_text(encoding="utf-8").split("\n")
    title = parts[0] if parts else ""
    description = parts[1] if len(parts) > 1 else ""
    return title, description


def _check_token(token_header: str | None) -> None:
    if UPLOAD_TOKEN and token_header != UPLOAD_TOKEN:
        raise HTTPException(401, "invalid upload token")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.post("/upload")
async def upload_image(
    image: UploadFile = File(...),
    title: str = Form("Money Bot"),
    description: str = Form(""),
    x_upload_token: str | None = None,
) -> dict:
    # FastAPI парсит заголовки через Header(...), но проще — взять из starlette напрямую
    # Здесь токен передаём только через Form, чтобы не усложнять (можно не задавать вообще)
    _check_token(x_upload_token)

    # Санитизация подписей: жёсткие лимиты длины.
    title = (title or "")[:120]
    description = (description or "")[:200]

    if image.content_type not in ("image/png", "image/jpeg"):
        raise HTTPException(415, "expected image/png or image/jpeg")

    data = await image.read()
    if not data:
        raise HTTPException(400, "empty image")
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(413, "image too large (max 5MB)")

    # Content-addressed id: одна и та же картинка всегда даёт один файл.
    # Если файл уже есть — просто обновляем mtime (чтобы prune-job знал что
    # ссылка живая) и не дублируем bytes на диск.
    card_id = _content_id(data)
    existing = _find_card_image(card_id)
    if existing is not None:
        try:
            import os as _os
            _os.utime(existing, None)
        except Exception:
            pass
        ext = existing.suffix.lstrip(".")
        return {
            "id": card_id,
            "page_url": f"{BASE_URL}/c/{card_id}",
            "image_url": f"{BASE_URL}/i/{card_id}.{ext}",
        }

    # Если включён WebP и пришёл PNG — конвертируем.
    out_data = data
    out_ext = "png" if image.content_type == "image/png" else "jpg"
    if IMAGE_FORMAT == "webp":
        try:
            from io import BytesIO
            from PIL import Image as PILImage
            img = PILImage.open(BytesIO(data))
            buf = BytesIO()
            img.save(buf, format="WEBP", quality=88, method=6)
            out_data = buf.getvalue()
            out_ext = "webp"
        except Exception:
            # Если что-то пошло не так — оставляем как пришло (PNG/JPG)
            pass

    target_path = STORAGE_DIR / f"{card_id}.{out_ext}"
    target_path.write_bytes(out_data)
    _save_meta(card_id, title, description)

    return {
        "id": card_id,
        "page_url": f"{BASE_URL}/c/{card_id}",
        "image_url": f"{BASE_URL}/i/{card_id}.{out_ext}",
    }


@app.get("/c/{card_id}", response_class=HTMLResponse)
async def card_page(card_id: str) -> str:
    meta = _load_meta(card_id)
    if meta is None or not _png_path(card_id).exists():
        raise HTTPException(404, "card not found")
    img_path = _find_card_image(card_id)
    ext = img_path.suffix.lstrip(".") if img_path else IMAGE_FORMAT
    img_url = f"{BASE_URL}/i/{card_id}.{ext}"
    # Минимально возможный HTML: только og:image и og:type=website.
    # Без og:title/description/site_name Telegram рендерит превью как чистую
    # медиа-карточку (как у CryptoBot), без хедера и заголовков.
    # Заголовок <title> пустой — иначе Telegram возьмёт его как название превью.
    return f"""<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<title> </title>
<meta property="og:type" content="website">
<meta property="og:image" content="{img_url}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="{img_url}">
</head><body style="margin:0;background:#000;">
<img src="{img_url}" style="display:block;width:100%;height:auto;">
</body></html>"""


@app.get("/i/{filename}")
async def card_image(filename: str) -> Response:
    # Принимаем {id}.webp или {id}.png
    if "." not in filename:
        raise HTTPException(404)
    card_id, _, ext = filename.rpartition(".")
    if ext not in ("webp", "png") or not card_id.isalnum() or len(card_id) > 32:
        raise HTTPException(404)
    # Файл может лежать в другом формате — отдаём что есть.
    path = _find_card_image(card_id)
    if not path:
        raise HTTPException(404)
    return Response(
        content=path.read_bytes(),
        media_type=_media_type_for(path),
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
        },
    )


@app.get("/health")
async def health() -> dict:
    files = list(STORAGE_DIR.glob("*.webp")) + list(STORAGE_DIR.glob("*.png"))
    return {
        "status": "ok",
        "storage_dir": str(STORAGE_DIR),
        "image_format": IMAGE_FORMAT,
        "cards_on_disk": len(files),
    }


@app.get("/_debug/keys")
async def debug_keys() -> dict:
    files = sorted(list(STORAGE_DIR.glob("*.webp")) + list(STORAGE_DIR.glob("*.png")))
    return {"count": len(files), "ids": [p.stem for p in files[:50]]}


# ---------------------------------------------------------------------------
# Доход/расход по категориям и месяцам (CSV для Google Sheets =IMPORTDATA).
# Защита — токен в query (?token=). Данные из fee_ledger (копятся вперёд).
# ---------------------------------------------------------------------------

INCOME_TOKEN = os.getenv("INCOME_TOKEN", "").strip()

# Внутренняя категория → строка в таблице.
_INCOME_ROWS = [
    ("send", "Комиссия отправки"),
    ("swap", "Комиссия обменов"),
    ("invoice", "Комиссия счетов"),
    ("subscription", "Комиссия подписок"),
    ("p2p", "Комиссия P2P"),
]
_EXPENSE_ROWS = [
    ("referral", "Расход: реф-выплаты"),
    ("gas", "Расход: газ-спонсор"),
]
_RU_MONTHS = [
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]


@app.get("/income.csv")
async def income_csv(token: str = "", year: int = 0) -> Response:
    if not INCOME_TOKEN or token != INCOME_TOKEN:
        raise HTTPException(status_code=403, detail="forbidden")

    from datetime import datetime as _dt
    from sqlalchemy import text as _text
    from app.db.session import SessionLocal

    yr = year or _dt.utcnow().year
    # (kind, category, month) -> сумма usd
    agg: dict[tuple[str, str, int], float] = {}
    async with SessionLocal() as db:
        rows = (await db.execute(_text(
            "SELECT kind, category, "
            "CAST(EXTRACT(MONTH FROM created_at) AS INTEGER) AS m, "
            "SUM(usd) AS s "
            "FROM fee_ledger "
            "WHERE CAST(EXTRACT(YEAR FROM created_at) AS INTEGER) = :yr "
            "GROUP BY kind, category, m"
        ), {"yr": yr})).all()
    for kind, category, m, s in rows:
        agg[(kind, category, int(m))] = float(s or 0)

    months = list(range(1, 13))  # Январь..Декабрь

    def _cell(v: float) -> str:
        return f"{v:.2f}"

    def _row(label: str, vals: list[float]) -> str:
        return ",".join([label] + [_cell(v) for v in vals])

    lines: list[str] = []
    lines.append(",".join(["Категория"] + [_RU_MONTHS[m - 1] for m in months]))

    # Доходы по категориям + итог.
    income_totals = [0.0] * 12
    for cat, label in _INCOME_ROWS:
        vals = [agg.get(("income", cat, m), 0.0) for m in months]
        for i, v in enumerate(vals):
            income_totals[i] += v
        lines.append(_row(label, vals))
    lines.append(_row("Доход (итого)", income_totals))

    # Расходы по категориям + итог.
    expense_totals = [0.0] * 12
    for cat, label in _EXPENSE_ROWS:
        vals = [agg.get(("expense", cat, m), 0.0) for m in months]
        for i, v in enumerate(vals):
            expense_totals[i] += v
        lines.append(_row(label, vals))
    lines.append(_row("Расход (итого)", expense_totals))

    # Чистыми.
    net = [income_totals[i] - expense_totals[i] for i in range(12)]
    lines.append(_row("Чистыми", net))

    csv = "\n".join(lines) + "\n"
    return Response(content=csv, media_type="text/csv; charset=utf-8")
