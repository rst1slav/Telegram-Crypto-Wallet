"""
SQLite → PostgreSQL data migration.

Usage on server:
  cd /root/MoneyTgBot
  source venv/bin/activate
  systemctl stop moneybot moneybot-web
  SQLITE_URL='sqlite+aiosqlite:///./money_bot.db' \
  PG_URL='postgresql+asyncpg://moneybot:<pass>@127.0.0.1/moneybot' \
    python -m app.scripts.migrate_sqlite_to_pg
  # Then update .env: DATABASE_URL=postgresql+asyncpg://... and start services.

Стратегия:
  1) create_all на pg (создаст все таблицы + native enum-типы)
  2) Читаем каждую таблицу из sqlite через ORM в правильном FK-порядке
  3) Льём в pg через ORM (SQLAlchemy сам сериализует Enum/Decimal/datetime)
  4) Обновляем SERIAL sequences (max(id)+1) — иначе следующий INSERT
     попадёт в id=1 и упадёт на UniqueViolation.
  5) Сверяем количество строк.

Идемпотентность: не предусмотрена — это разовая операция. Перед повторным
прогоном дропнуть pg-базу (DROP DATABASE moneybot; CREATE DATABASE ...).
"""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Type

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession, async_sessionmaker, create_async_engine,
)

from app.db.base import Base
from app.db.models import (
    Account,
    AddressBook,
    Address,
    BalanceSnapshot,
    Category,
    Cheque,
    ChequeActivation,
    DailyRateSnapshot,
    FxRate,
    GeneratedReport,
    Invoice,
    InvoicePayment,
    Jetton,
    NotificationSetting,
    OrphanedTopic,
    ProfileSnapshot,
    ReferralReward,
    SubChannel,
    SubSpecialOffer,
    SubTariff,
    Subscription,
    Transaction,
    User,
)


# Порядок важен: parent → child (FK references).
MIGRATION_ORDER: list[Type] = [
    User,            # → users (referenced by всё)
    Account,         # → accounts (FK users)
    Jetton,          # → jettons (referenced by transactions)
    Address,         # → addresses (referenced by transactions)
    Category,        # → categories (referenced by transactions)
    Transaction,     # → transactions (FK users/accounts/jettons/addresses/categories)
    AddressBook,
    OrphanedTopic,
    BalanceSnapshot,
    FxRate,
    DailyRateSnapshot,
    ProfileSnapshot,
    GeneratedReport,
    Cheque,
    ChequeActivation,
    ReferralReward,        # FK users
    NotificationSetting,   # FK users
    Invoice,               # FK users
    InvoicePayment,        # FK invoices, users
    SubChannel,            # FK users
    SubTariff,             # FK sub_channels
    Subscription,          # FK users, sub_channels, sub_tariffs
    SubSpecialOffer,       # FK sub_tariffs
]


async def _copy_table(
    model: Type, src: AsyncSession, dst: AsyncSession, batch: int = 500,
) -> int:
    """Читает все строки модели из src, льёт в dst батчами. Возвращает count."""
    rows = (await src.execute(select(model))).scalars().all()
    if not rows:
        return 0

    columns = [c.name for c in model.__table__.columns]
    total = 0
    for i in range(0, len(rows), batch):
        chunk = rows[i : i + batch]
        # Создаём новые ORM-объекты с теми же значениями — старые привязаны к
        # src-session'у, .add() в другой сессии падает.
        for row in chunk:
            values = {col: getattr(row, col) for col in columns}
            dst.add(model(**values))
        await dst.commit()
        total += len(chunk)
    return total


async def _bump_sequences(dst_engine) -> None:
    """
    После INSERT'ов с явным id pg sequence остаётся = 1, и следующий
    auto-INSERT упадёт на UniqueViolation. Прокручиваем каждую sequence
    до MAX(id)+1.
    """
    async with dst_engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        for model in MIGRATION_ORDER:
            tname = model.__tablename__
            try:
                await conn.execute(text(
                    f"SELECT setval("
                    f"  pg_get_serial_sequence('{tname}', 'id'), "
                    f"  COALESCE((SELECT MAX(id) FROM {tname}), 1)"
                    f")"
                ))
            except Exception as exc:
                print(f"[seq] {tname}: {exc}", file=sys.stderr)


async def _verify_counts(src_engine, dst_engine) -> bool:
    """Сверяем COUNT(*) по каждой таблице. True если всё совпало."""
    ok = True
    SrcS = async_sessionmaker(src_engine, expire_on_commit=False)
    DstS = async_sessionmaker(dst_engine, expire_on_commit=False)
    for model in MIGRATION_ORDER:
        async with SrcS() as ss, DstS() as ds:
            sc = (await ss.execute(
                text(f"SELECT COUNT(*) FROM {model.__tablename__}")
            )).scalar()
            dc = (await ds.execute(
                text(f"SELECT COUNT(*) FROM {model.__tablename__}")
            )).scalar()
        mark = "✓" if sc == dc else "✗"
        print(f"  {mark} {model.__tablename__}: sqlite={sc} pg={dc}")
        if sc != dc:
            ok = False
    return ok


async def main() -> int:
    src_url = os.environ.get("SQLITE_URL") or "sqlite+aiosqlite:///./money_bot.db"
    pg_url = os.environ.get("PG_URL")
    if not pg_url:
        print(
            "ERROR: PG_URL не задан. Пример:\n"
            "  PG_URL='postgresql+asyncpg://moneybot:pass@127.0.0.1/moneybot'",
            file=sys.stderr,
        )
        return 2

    print(f"source: {src_url}")
    print(f"target: {pg_url.split('@')[-1] if '@' in pg_url else pg_url}")

    src_engine = create_async_engine(src_url)
    dst_engine = create_async_engine(pg_url)

    # 1) Создаём схему на pg.
    print("[1/4] create schema on pg...")
    async with dst_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # 2) Копируем данные таблица за таблицей.
    print("[2/4] copying tables (parent → child)...")
    SrcS = async_sessionmaker(src_engine, expire_on_commit=False)
    DstS = async_sessionmaker(dst_engine, expire_on_commit=False)
    for model in MIGRATION_ORDER:
        async with SrcS() as src_s, DstS() as dst_s:
            n = await _copy_table(model, src_s, dst_s)
        print(f"  {model.__tablename__}: {n}")

    # 3) Bump SERIAL sequences до MAX(id).
    print("[3/4] bumping pg sequences...")
    await _bump_sequences(dst_engine)

    # 4) Verify.
    print("[4/4] verifying row counts...")
    ok = await _verify_counts(src_engine, dst_engine)

    await src_engine.dispose()
    await dst_engine.dispose()
    if ok:
        print("\n✓ migration complete")
        return 0
    print("\n✗ row count mismatch — НЕ переключай DATABASE_URL пока не разберёшься")
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
