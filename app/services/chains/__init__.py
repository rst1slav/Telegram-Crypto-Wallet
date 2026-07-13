"""
Реестр блокчейн-адаптеров. Роутинг по `Account.chain`.

    from app.services.chains import get_adapter
    adapter = get_adapter(account.chain)
    coins, price = await adapter.get_coins(account)

Неизвестная/пустая сеть → TON (обратная совместимость: у старых аккаунтов
chain может быть NULL до миграции).
"""
from __future__ import annotations

from functools import lru_cache

from app.services.chains.base import ChainAdapter


@lru_cache(maxsize=8)
def get_adapter(chain: str | None) -> ChainAdapter:
    key = (chain or "ton").lower()
    if key == "evm":
        from app.services.chains.evm import EvmAdapter
        return EvmAdapter()
    from app.services.chains.ton import TonAdapter
    return TonAdapter()


def supported_chains() -> list[str]:
    """Сети, доступные для создания кошелька (EVM — только если включён в конфиге)."""
    from app.config import get_settings
    chains = ["ton"]
    if getattr(get_settings(), "evm_enabled", False):
        chains.append("evm")
    return chains
