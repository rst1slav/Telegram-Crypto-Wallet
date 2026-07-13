"""
Счета (invoices) — создатель публикует счёт, другие пользователи платят ему
напрямую (плательщик → primary-кошелёк создателя). Phase 1: создание,
управление, архив (без on-chain оплаты — она в Phase 2).
"""

from __future__ import annotations

import json
import logging
from app.localization import t
import secrets
import string
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Invoice, InvoiceStatus, User

log = logging.getLogger(__name__)

MIN_CLOSE_USD = Decimal("0.001")
MIN_PAYMENT_FLOOR_USD = Decimal("0.001")
# Комиссия сервиса: 0.5% со всех платежей.
INVOICE_FEE_PCT = Decimal("0.005")
INVOICE_FEE_THRESHOLD_USD = Decimal("0")  # порог снят (комиссия со всех сумм)
MAX_DESCRIPTION_LEN = 500
MAX_REWARD_LEN = 2048
MAX_COMMENT_LEN = 1024
MAX_CURRENCIES = 15

_SLUG_ALPHABET = string.ascii_letters + string.digits

# Известные тикеры → (master_address, decimals). TON обрабатывается отдельно.
KNOWN_JETTONS: dict[str, tuple[str, int]] = {
    "USDT": ("EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs", 6),
    "USDC": ("EQB-MPwrd1G6WKNkLz_VnV6WqBDd142KMQv-g1O-8QUA3728", 6),
    "NOT":  ("EQAvlWFDxGF2lXm67y4yzC17wYKD9A0guwPkMs1gOsM__NOT", 9),
}


class InvoiceError(Exception):
    pass


async def _unique_slug(db: AsyncSession) -> str:
    for _ in range(20):
        slug = "".join(secrets.choice(_SLUG_ALPHABET) for _ in range(12))
        exists = (
            await db.execute(select(Invoice.id).where(Invoice.slug == slug))
        ).scalar_one_or_none()
        if exists is None:
            return slug
    raise InvoiceError(t.SVC_INV_SLUG_FAILED)


# ---------------------------------------------------------------------------
# Валюты
# ---------------------------------------------------------------------------

async def resolve_currency(token: str) -> dict | None:
    """
    token → {symbol, master|None, decimals}. Принимаем:
      • TON (native);
      • известный тикер (USDT/USDC/NOT);
      • адрес jetton-master (EQ.../UQ...) — резолвим метадату через TonAPI.
    None — если не распознали / не существует.
    """
    raw = (token or "").strip()
    if not raw:
        return None
    sym = raw.upper().replace("₮", "T")
    if sym == "TON":
        return {"symbol": "TON", "master": None, "decimals": 9}
    if sym in KNOWN_JETTONS:
        m, d = KNOWN_JETTONS[sym]
        return {"symbol": sym, "master": m, "decimals": d}
    # Адрес jetton-master?
    if len(raw) >= 48 and raw[:2] in {"EQ", "UQ", "kQ", "0Q", "Ef", "Uf"}:
        info = await _tonapi_jetton_info(raw)
        if info:
            return info
    return None


async def _tonapi_jetton_info(address: str) -> dict | None:
    from app.config import get_settings
    from app.services.http_client import get_http_client
    from app.services.tonapi_pool import next_key
    base = get_settings().ton_api_url
    key = next_key() or ""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        r = await get_http_client().get(
            f"{base}/jettons/{address}", headers=headers, timeout=12,
        )
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None
    meta = data.get("metadata") or {}
    symbol = (meta.get("symbol") or "").upper().replace("₮", "T")
    if not symbol:
        return None
    try:
        decimals = int(meta.get("decimals", 9))
    except Exception:
        decimals = 9
    return {"symbol": symbol, "master": address, "decimals": decimals}


def parse_currencies(invoice: Invoice) -> list[dict]:
    if invoice.accept_any:
        return []
    raw = invoice.accepted_currencies_json or ""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_currencies(invoice: Invoice, currencies: list[dict]) -> None:
    invoice.accepted_currencies_json = json.dumps(currencies, ensure_ascii=False)


def currencies_label(invoice: Invoice) -> str:
    """Строка валют для текста счёта: 'USDT, TON, NOT' или 'любой валюте'."""
    if invoice.accept_any:
        return t.INV_ANY_CURRENCY
    syms = [c.get("symbol", "?") for c in parse_currencies(invoice)]
    return ", ".join(syms) if syms else t.INV_ANY_CURRENCY


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

async def create_invoice(
    db: AsyncSession, *, user: User, kind: str,
    currencies: list[dict], accept_any: bool,
    close_amount_usd: Decimal | None, min_payment_usd: Decimal | None,
    creator_topic_id: int | None = None,
    fixed_amount: Decimal | None = None,
) -> Invoice:
    slug = await _unique_slug(db)
    inv = Invoice(
        slug=slug, creator_user_id=user.id,
        kind="single" if kind == "single" else "multi",
        accept_any=accept_any,
        accepted_currencies_json=(
            None if accept_any else json.dumps(currencies, ensure_ascii=False)
        ),
        close_amount_usd=close_amount_usd,
        min_payment_usd=min_payment_usd,
        fixed_amount=fixed_amount,
        status=InvoiceStatus.ACTIVE,
        creator_topic_id=creator_topic_id,
    )
    db.add(inv)
    await db.commit()
    await db.refresh(inv)
    log.info("invoice created: id=%s slug=%s user=%s kind=%s", inv.id, slug, user.id, inv.kind)
    return inv


async def get_by_slug(db: AsyncSession, slug: str) -> Invoice | None:
    return (
        await db.execute(select(Invoice).where(Invoice.slug == slug))
    ).scalar_one_or_none()


async def get_by_id(db: AsyncSession, invoice_id: int) -> Invoice | None:
    return (
        await db.execute(select(Invoice).where(Invoice.id == invoice_id))
    ).scalar_one_or_none()


async def list_active(db: AsyncSession, user_id: int) -> list[Invoice]:
    return list((
        await db.execute(
            select(Invoice).where(
                Invoice.creator_user_id == user_id,
                Invoice.status == InvoiceStatus.ACTIVE,
            ).order_by(Invoice.created_at.desc())
        )
    ).scalars().all())


async def list_archived(db: AsyncSession, user_id: int) -> list[Invoice]:
    return list((
        await db.execute(
            select(Invoice).where(
                Invoice.creator_user_id == user_id,
                Invoice.status == InvoiceStatus.CLOSED,
            ).order_by(Invoice.closed_at.desc())
        )
    ).scalars().all())


async def close_invoice(db: AsyncSession, invoice: Invoice) -> None:
    from datetime import datetime
    invoice.status = InvoiceStatus.CLOSED
    invoice.closed_at = datetime.utcnow()
    await db.commit()


async def delete_invoice(db: AsyncSession, invoice: Invoice) -> None:
    await db.delete(invoice)
    await db.commit()
