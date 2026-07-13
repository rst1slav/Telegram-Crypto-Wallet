"""
P2P — расчёт «биржевого курса» крипты в фиате: rate = crypto_usd × usd_fiat.

crypto_usd: стейблы=1, TON через TonService.ton_price_usd, прочие — через
swap-котировку к USDT (best-effort). usd_fiat: USD=1, UAH живой (НБУ), прочие —
статические приближения (TODO: подключить живой fx-источник по всем валютам).
"""
from __future__ import annotations

import logging
import time as _time
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Currency

log = logging.getLogger(__name__)

_STABLES = {"USDT", "USDC", "DAI", "BUSD", "TUSD"}

# Кеш USD-цены НЕстейбл-жетонов (swap-котировка к USDT — медленный on-chain/DEX
# вызов). Листание ордеров / ввод суммы пересчитывают курс на каждый рендер;
# держим цену 60с, чтобы не дёргать DEX каждый раз.
_CRYPTO_USD_CACHE: dict[str, tuple[Decimal, float]] = {}
_CRYPTO_USD_TTL = 60.0  # сек

# Приближённые курсы USD→фиат (fallback). UAH считается живым отдельно.
_USD_FIAT_FALLBACK: dict[str, Decimal] = {
    "USD": Decimal("1"),
    "EUR": Decimal("0.92"),
    "RUB": Decimal("90"),
    "UAH": Decimal("41"),
    "KZT": Decimal("480"),
    "BYN": Decimal("3.2"),
    "UZS": Decimal("12600"),
}


async def crypto_usd_price(symbol: str) -> Decimal | None:
    sym = (symbol or "").upper()
    if sym in _STABLES:
        return Decimal("1")
    if sym == "TON":
        try:
            from app.services.ton_service import TonService
            price = await TonService().ton_price_usd()
            return Decimal(price) if price else None
        except Exception:
            return None
    # Прочие жетоны — через swap-котировку 1 sym → USDT (кешируем на 60с).
    cached = _CRYPTO_USD_CACHE.get(sym)
    if cached and (_time.time() - cached[1]) < _CRYPTO_USD_TTL:
        return cached[0]
    try:
        from app.services import swap_service
        if swap_service.is_swap_supported(sym):
            q = await swap_service.get_quote(from_symbol=sym, to_symbol="USDT", amount_in=Decimal("1"))
            price = Decimal(q["amount_out"])
            _CRYPTO_USD_CACHE[sym] = (price, _time.time())
            return price
    except Exception:
        pass
    return None


async def usd_to_fiat(db: AsyncSession, fiat: str) -> Decimal:
    code = (fiat or "USD").upper()
    if code == "USD":
        return Decimal("1")
    if code == "UAH":
        try:
            from app.services.fx_service import FxService
            return await FxService().latest_uah_per_usd(db)
        except Exception:
            pass
    return _USD_FIAT_FALLBACK.get(code, Decimal("1"))


async def exchange_rate(db: AsyncSession, crypto: str, fiat: str) -> Decimal | None:
    """Цена 1 единицы крипты в фиате по «биржевому» курсу, либо None."""
    cu = await crypto_usd_price(crypto)
    if cu is None:
        return None
    return cu * await usd_to_fiat(db, fiat)
