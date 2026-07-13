"""
Абстракция блокчейн-сети (ChainAdapter).

Каждая поддерживаемая сеть (TON, EVM, …) реализует один интерфейс: деривация
адреса из сида, валидация адреса, чтение балансов (монеты), отправка, ссылка на
эксплорер. Роутинг по `Account.chain` — в app/services/chains/__init__.py.

Формат монеты (`get_coins`) — тот же dict, что исторически отдаёт
profile._fetch_wallet_coins, чтобы UI/send-flow не переписывать:
  {symbol, amount(Decimal), usd_value(Decimal|None), unit_usd(Decimal|None),
   master_address(str, "" если нет), decimals(int)}
"""
from __future__ import annotations

import abc
from decimal import Decimal


class ChainAdapter(abc.ABC):
    chain: str = ""
    native_symbol: str = ""

    @abc.abstractmethod
    async def derive(self, seed: str) -> tuple[str | None, list[str]]:
        """(активный_адрес|None, все_кандидаты) из seed-фразы."""

    @abc.abstractmethod
    def validate_address(self, address: str) -> bool:
        """Синтаксически валиден ли адрес получателя в этой сети."""

    @abc.abstractmethod
    async def get_coins(self, account) -> tuple[list[dict], Decimal | None]:
        """(coins, native_price_usd). coins в формате см. модуль-докстринг."""

    @abc.abstractmethod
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
        """Подписать и отправить перевод. Возвращает tx-хеш."""

    @abc.abstractmethod
    def explorer_tx_url(self, tx_hash: str) -> str:
        """Ссылка на транзакцию в эксплорере."""
