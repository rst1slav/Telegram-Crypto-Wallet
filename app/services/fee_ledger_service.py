"""
Учёт дохода/расхода (fee_ledger) для аналитики и выгрузки в Google Sheets.

Пишется по факту каждой операции в ОТДЕЛЬНОЙ транзакции, чтобы сбой учёта
никогда не ломал саму операцию. Все суммы — в USD.
"""
from __future__ import annotations

import logging
from decimal import Decimal

from app.db.models import FeeLedger
from app.db.session import SessionLocal

log = logging.getLogger(__name__)


async def record(kind: str, category: str, usd, note: str | None = None) -> None:
    """Записать строку учёта. Никогда не бросает исключение."""
    try:
        amt = Decimal(str(usd if usd is not None else 0))
    except Exception:
        return
    if amt <= 0:
        return
    try:
        async with SessionLocal() as db:
            db.add(FeeLedger(
                kind=kind, category=category, usd=amt,
                note=(note[:128] if note else None),
            ))
            await db.commit()
    except Exception as exc:
        log.warning("fee_ledger record failed (%s/%s): %r", kind, category, exc)


async def income(category: str, usd, note: str | None = None) -> None:
    await record("income", category, usd, note)


async def expense(category: str, usd, note: str | None = None) -> None:
    await record("expense", category, usd, note)
