"""
TonAdapter — обёртка над существующей TON-логикой (перенос, не переписывание).

Делегирует в:
  • wallet_derive.derive_address_from_seed — деривация;
  • profile._ton_wallet_coins — балансы/монеты;
  • send_service.execute_transfer — отправка.
"""
from __future__ import annotations

from decimal import Decimal

from app.services.chains.base import ChainAdapter


class TonAdapter(ChainAdapter):
    chain = "ton"
    native_symbol = "TON"

    async def derive(self, seed: str) -> tuple[str | None, list[str]]:
        from app.services.wallet_derive import derive_address_from_seed
        return await derive_address_from_seed(seed)

    def validate_address(self, address: str) -> bool:
        try:
            from pytoniq_core import Address
            Address(address)
            return True
        except Exception:
            return False

    async def get_coins(self, account):
        # Ленивый импорт: profile — тяжёлый handler-модуль, тянуть его на уровне
        # модуля нельзя (циклы). _ton_wallet_coins = «сырая» TON-логика монет.
        from app.bot.handlers.profile import _ton_wallet_coins
        return await _ton_wallet_coins(account)

    async def send(
        self,
        *,
        seed: str,
        from_address: str,
        to_address: str,
        symbol: str,
        amount: Decimal,
        fee_amount: Decimal | None = None,
        fee_symbol: str | None = None,
        contract: str | None = None,
        decimals: int | None = None,
    ) -> str:
        from app.services.send_service import execute_transfer
        return await execute_transfer(
            seed_phrase=seed,
            from_address=from_address,
            to_address=to_address,
            symbol=symbol,
            amount=amount,
            fee_amount=fee_amount,
            fee_symbol=fee_symbol,
            jetton_master=contract,
            jetton_decimals=decimals,
        )

    def explorer_tx_url(self, tx_hash: str) -> str:
        return f"https://tonviewer.com/transaction/{tx_hash}"
