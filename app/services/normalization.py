"""
Lookup-table helpers для нормализованной схемы.

Раньше `Transaction` хранила тикер жетона первым словом description, адрес
получателя как `recipient_ref String(128)`, категорию как `category String(128)`.
Теперь — FK на справочники `jettons` / `addresses` / `categories`.

Эти helpers вызываются из writers (ton_service, ledger_service) при вставке
новых строк и из миграции при бэкфилле существующих.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Address, Category, Jetton


async def get_or_create_jetton(
    db: AsyncSession,
    *,
    master_address: str | None,
    ticker: str,
    decimals: int = 9,
) -> Jetton:
    """
    Lookup по master_address если он задан, иначе по ticker. Создаёт новую
    запись если нет совпадения. db.commit() — на стороне вызывающего.
    """
    ticker = (ticker or "").strip().upper()
    if not ticker:
        ticker = "?"
    if master_address:
        row = (
            await db.execute(
                select(Jetton).where(Jetton.master_address == master_address)
            )
        ).scalars().first()
        if row is not None:
            return row
    else:
        row = (
            await db.execute(
                select(Jetton).where(
                    Jetton.master_address.is_(None),
                    Jetton.ticker == ticker,
                )
            )
        ).scalars().first()
        if row is not None:
            return row
    new = Jetton(master_address=master_address or None, ticker=ticker, decimals=decimals)
    db.add(new)
    await db.flush()
    return new


async def get_or_create_address(db: AsyncSession, address: str) -> Address | None:
    address = (address or "").strip()
    if not address:
        return None
    row = (
        await db.execute(select(Address).where(Address.address == address))
    ).scalars().first()
    if row is not None:
        return row
    new = Address(address=address)
    db.add(new)
    await db.flush()
    return new


async def get_or_create_category(db: AsyncSession, name: str) -> Category | None:
    name = (name or "").strip()
    if not name:
        return None
    row = (
        await db.execute(select(Category).where(Category.name == name))
    ).scalars().first()
    if row is not None:
        return row
    new = Category(name=name)
    db.add(new)
    await db.flush()
    return new
