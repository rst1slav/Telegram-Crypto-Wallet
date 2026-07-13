"""
Сколько юзеров имеют суммарный баланс по кошелькам больше $1 (или другого порога).
Балансы тянутся on-chain, поэтому запускать НА СЕРВЕРЕ (там прод-БД и TonAPI-ключи).

    python -m scripts.count_users_over_usd        # порог $1
    python -m scripts.count_users_over_usd 5      # порог $5
"""
import asyncio
import sys
from decimal import Decimal

from sqlalchemy import select

from app.bot.handlers.profile import _fetch_wallet_coins
from app.db.models import Account, AccountType
from app.db.session import SessionLocal


async def main(threshold: Decimal) -> None:
    async with SessionLocal() as db:
        accounts = (await db.execute(select(Account).where(
            Account.account_type == AccountType.TON_WALLET,
            Account.is_active.is_(True),
        ))).scalars().all()

    totals: dict[int, Decimal] = {}
    for acc in accounts:
        try:
            coins, _ = await _fetch_wallet_coins(acc)
            usd = sum((Decimal(str(c["usd_value"])) for c in coins if c.get("usd_value")), Decimal("0"))
        except Exception:
            usd = Decimal("0")
        totals[acc.user_id] = totals.get(acc.user_id, Decimal("0")) + usd

    over = sum(1 for tot in totals.values() if tot > threshold)
    print(f"Юзеров с балансом > ${threshold}: {over} (из {len(totals)} с кошельками)")


if __name__ == "__main__":
    thr = Decimal(sys.argv[1]) if len(sys.argv) > 1 else Decimal("1")
    asyncio.run(main(thr))
