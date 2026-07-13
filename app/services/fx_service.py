from datetime import datetime
from decimal import Decimal

import httpx
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Currency, FxRate
from app.services.http_client import get_http_client


class FxService:
    def __init__(self) -> None:
        self.settings = get_settings()

    async def refresh_uah_usd(self, db: AsyncSession) -> Decimal:
        rate = await self._fetch_uah_per_usd_from_nbu()
        if rate is None:
            raise RuntimeError("Cannot fetch USD/UAH rate from NBU")

        # FxRate хранит только «последнюю» котировку на пару — историю ведёт
        # daily_rate_snapshots. Раньше каждый refresh добавлял новую строку,
        # таблица росла линейно во времени. Теперь — UPSERT (1 строка на пару).
        existing = (
            await db.execute(
                select(FxRate).where(
                    FxRate.base_currency == Currency.USD,
                    FxRate.quote_currency == Currency.UAH,
                ).limit(1)
            )
        ).scalars().first()
        if existing is None:
            db.add(
                FxRate(
                    base_currency=Currency.USD,
                    quote_currency=Currency.UAH,
                    rate=rate,
                    rate_at=datetime.utcnow(),
                )
            )
        else:
            existing.rate = rate
            existing.rate_at = datetime.utcnow()
        await db.commit()
        return rate

    async def _fetch_uah_per_usd_from_nbu(self) -> Decimal | None:
        # National Bank of Ukraine official rate — UAH per 1 USD (code 840).
        # Public, no API key. Returns [{"r030":840,"rate":44.81,"cc":"USD",...}].
        url = f"{self.settings.nbu_api_url}/NBUStatService/v1/statdirectory/exchange?valcode=USD&json"
        try:
            response = await get_http_client().get(url, timeout=10)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return None

        for item in data:
            if item.get("r030") == 840 and item.get("rate"):
                return Decimal(str(item["rate"]))
        return None

    async def latest_uah_per_usd(self, db: AsyncSession) -> Decimal:
        stmt = (
            select(FxRate)
            .where(FxRate.base_currency == Currency.USD, FxRate.quote_currency == Currency.UAH)
            .order_by(desc(FxRate.rate_at))
            .limit(1)
        )
        rate = (await db.execute(stmt)).scalars().first()
        if rate:
            return Decimal(rate.rate)
        fetched = await self._fetch_uah_per_usd_from_nbu()
        if fetched is not None:
            return fetched
        return Decimal("40.00")

    async def convert_to_uah(self, db: AsyncSession, amount: Decimal, currency: Currency) -> Decimal:
        if currency == Currency.UAH:
            return amount
        return amount * await self.latest_uah_per_usd(db)
