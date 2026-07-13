"""Юнит-тесты комиссии отправки: коридор [min; cap], валюта, режимы."""
from decimal import Decimal

from app.bot.handlers.profile import (
    _coin_fee, _send_fee_pct, SEND_FEE_MIN_USD, SEND_FEE_CAP_USD,
)


def test_fee_zero_when_amount_unknown() -> None:
    fee, sym = _coin_fee("USDT", Decimal("1"), None, fee_mode="same", amount_usd=None)
    assert fee == Decimal("0")
    assert sym == "USDT"


def test_fee_floored_to_min() -> None:
    # Мелкая сумма → комиссия упирается в нижний порог.
    fee, sym = _coin_fee("USDT", Decimal("1"), None, fee_mode="same", amount_usd=Decimal("1"))
    assert sym == "USDT"
    assert fee == SEND_FEE_MIN_USD  # unit=1 (стейбл) → USD==coin


def test_fee_capped_to_max() -> None:
    # Крупная сумма → комиссия упирается в потолок.
    fee, _ = _coin_fee("USDT", Decimal("1"), None, fee_mode="same", amount_usd=Decimal("100000"))
    assert fee == SEND_FEE_CAP_USD


def test_fee_within_corridor_is_percent() -> None:
    pct = _send_fee_pct("same")
    amount_usd = Decimal("10")
    expected = (amount_usd * pct)
    # внутри коридора (0.05..0.20): 10*0.006=0.06
    assert SEND_FEE_MIN_USD <= expected <= SEND_FEE_CAP_USD
    fee, sym = _coin_fee("USDT", Decimal("1"), None, fee_mode="same", amount_usd=amount_usd)
    assert sym == "USDT"
    assert fee == expected.quantize(Decimal("0.00000001"))


def test_fee_mode_ton_uses_ton_price_and_currency() -> None:
    ton_price = Decimal("5")
    fee, sym = _coin_fee("USDT", Decimal("1"), ton_price, fee_mode="ton", amount_usd=Decimal("100"))
    assert sym == "TON"
    # комиссия в коридоре по USD, переведена в TON по цене
    assert fee == (SEND_FEE_CAP_USD / ton_price).quantize(Decimal("0.00000001"))


def test_send_fee_pct_modes_differ() -> None:
    assert _send_fee_pct("ton") < _send_fee_pct("same")  # GRAM-режим дешевле
    assert _send_fee_pct("ton") > 0
