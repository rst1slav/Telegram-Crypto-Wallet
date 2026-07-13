"""
P2P-эскроу: заморозка крипты продавца на время сделки.

При принятии сделки крипта продавца уходит на эскроу-кошелёк
(P2P_ESCROW_ADDRESS), а после подтверждения оплаты — покупателю. Если env
не задан — is_configured()=False, и слой сделок работает без блокировки
средств (только координация).

Сид эскроу — в env P2P_ESCROW_SEED (не коммитить). Паттерн повторяет
cheque_service (user→treasury→user) через send_service.execute_transfer.
"""
from __future__ import annotations

import logging
from decimal import Decimal

from app.config import get_settings
from app.services.send_service import execute_transfer

log = logging.getLogger(__name__)


def _cfg() -> tuple[str, str]:
    s = get_settings()
    return (s.p2p_escrow_seed or "").strip(), (s.p2p_escrow_address or "").strip()


def is_configured() -> bool:
    seed, addr = _cfg()
    return bool(seed and addr)


def escrow_address() -> str:
    return _cfg()[1]


async def lock_to_escrow(*, source_seed: str, from_address: str, symbol: str, amount: Decimal) -> str:
    """Продавец → эскроу. Возвращает tx_hash. Бросает SendError при провале."""
    _, escrow = _cfg()
    return await execute_transfer(
        seed_phrase=source_seed,
        from_address=from_address,
        to_address=escrow,
        symbol=symbol,
        amount=amount,
        memo="p2p-lock",
        fee_amount=Decimal("0"),
        fee_symbol=None,
    ) or ""


async def release_from_escrow(*, to_address: str, symbol: str, amount: Decimal) -> str:
    """Эскроу → покупатель. Возвращает tx_hash. Бросает SendError при провале."""
    seed, escrow = _cfg()
    return await execute_transfer(
        seed_phrase=seed,
        from_address=escrow,
        to_address=to_address,
        symbol=symbol,
        amount=amount,
        memo="p2p-release",
        fee_amount=Decimal("0"),
        fee_symbol=None,
    ) or ""
