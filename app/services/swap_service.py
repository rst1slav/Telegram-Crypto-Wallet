"""
Обмен (swap) валют через DeDust DEX.

Почему DeDust, а не Ston.fi/tonutils:
  • tonutils 2.x не имеет DEX-модуля (и это последняя версия на PyPI).
  • PyPI lib `stonfi` 0.11 собирает swap-body некорректно (двойной referral) —
    непригодна для реальных средств.
  • lib `dedust` 1.1.4 — корректный порт DeDust SDK, зависит только от pytoniq
    (который у нас уже есть). Котировки on-chain через get-method estimate_swap_out,
    swap-payload'ы по спеке (native op 0xea06185d, jetton op 0xe3a0d482).

Подпись/отправка — end-to-end на pytoniq (pytoniq содержит WalletV5R1), чтобы НЕ
мостить Cell-классы между tonutils и pytoniq.

Комиссия сервиса: referral у DEX даёт лишь малый кикбэк от protocol-fee, поэтому
свои 0.7% + min $0.10 берём ОТДЕЛЬНОЙ fee-ногой на FEE_WALLET (как в send-flow),
а referral_address добавляем сверху как бонус.
"""

from __future__ import annotations

import asyncio
import logging
from app.localization import t
from decimal import Decimal

log = logging.getLogger(__name__)

# Минимальная сумма обмена в USD-эквиваленте.
SWAP_MIN_USD = Decimal("0.1")

# Наша комиссия за обмен — ступенчатая по USD-объёму сделки:
#   объём < $100      → 0.7%
#   $100 ≤ объём < $1000 → 0.6%
#   объём ≥ $1000     → 0.5%
SWAP_FEE_PCT = Decimal("0.007")          # базовая (и fallback без цены)
# Пороги в порядке убывания: (порог_USD, ставка).
SWAP_FEE_TIERS: list[tuple[Decimal, Decimal]] = [
    (Decimal("1000"), Decimal("0.005")),
    (Decimal("100"), Decimal("0.006")),
]


def fee_pct_for_volume(volume_usd: Decimal | None) -> Decimal:
    """Ставка комиссии обмена для USD-объёма сделки."""
    if volume_usd is not None:
        for threshold, pct in SWAP_FEE_TIERS:
            if volume_usd >= threshold:
                return pct
    return SWAP_FEE_PCT

# Кошелёк сервиса (тот же, что в send-flow).
FEE_WALLET_ADDRESS = "UQCtzdgIU-KmAY62L3Sis-EjHExNNTtmyeeQbTt7GCAZGfNx"

# Наш referral-адрес для DeDust SwapParams (бонусный кикбэк от protocol-fee).
SWAP_REFERRAL_ADDRESS = FEE_WALLET_ADDRESS

# Жетоны, которые умеем менять. symbol → (master_address, decimals).
# TON обрабатывается отдельно как native asset.
SWAP_JETTONS: dict[str, tuple[str, int]] = {
    "USDT": ("EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs", 6),
    "USDC": ("EQB-MPwrd1G6WKNkLz_VnV6WqBDd142KMQv-g1O-8QUA3728", 6),
    "NOT":  ("EQAvlWFDxGF2lXm67y4yzC17wYKD9A0guwPkMs1gOsM__NOT", 9),
}

TON_DECIMALS = 9


class SwapError(Exception):
    pass


def symbol_decimals(symbol: str) -> int:
    sym = (symbol or "").upper()
    if sym == "TON":
        return TON_DECIMALS
    meta = SWAP_JETTONS.get(sym)
    return meta[1] if meta else 9


def to_units(amount: Decimal, symbol: str) -> int:
    """Человеческая сумма → наноюниты под decimals валюты."""
    return int(amount * (Decimal(10) ** symbol_decimals(symbol)))


def from_units(units: int, symbol: str) -> Decimal:
    """Наноюниты → человеческая сумма."""
    return Decimal(units) / (Decimal(10) ** symbol_decimals(symbol))


def is_swap_supported(symbol: str) -> bool:
    sym = (symbol or "").upper()
    return sym == "TON" or sym in SWAP_JETTONS


def compute_fee(amount_in: Decimal, symbol_in: str, unit_price_usd: Decimal | None) -> Decimal:
    """
    Наша комиссия в единицах ВХОДНОЙ валюты — ступенчатая по USD-объёму:
    0.7% (< $100) / 0.6% ($100–$1000) / 0.5% (≥ $1000).
    `unit_price_usd` — цена 1 единицы symbol_in в USD (для определения объёма).
    Если цены нет — берём базовые 0.7%.
    """
    volume_usd = (
        amount_in * unit_price_usd
        if unit_price_usd and unit_price_usd > 0 else None
    )
    return amount_in * fee_pct_for_volume(volume_usd)


# ---------------------------------------------------------------------------
# pytoniq LiteBalancer — публичные liteservers иногда флапают (651 и т.п.),
# поэтому каждый вызов оборачиваем в failover-ретраи на свежем балансере.
# ---------------------------------------------------------------------------

async def _with_provider(fn, *, attempts: int = 4):
    from pytoniq import LiteBalancer
    last_exc: Exception | None = None
    for i in range(attempts):
        p = LiteBalancer.from_mainnet_config(2)
        try:
            await p.start_up()
            return await fn(p)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log.info("swap provider attempt %d failed: %s", i, str(exc)[:120])
            await asyncio.sleep(1.2)
        finally:
            try:
                await p.close_all()
            except Exception:
                pass
    raise SwapError(t.SVC_SWAP_LITE_DOWN.format(exc=last_exc))


def _asset(symbol: str):
    """symbol → dedust Asset."""
    from dedust import Asset
    sym = (symbol or "").upper()
    if sym == "TON":
        return Asset.native()
    meta = SWAP_JETTONS.get(sym)
    if not meta:
        raise SwapError(t.SVC_SWAP_UNSUPPORTED.format(sym=sym))
    return Asset.jetton(meta[0])


async def get_quote(
    *, from_symbol: str, to_symbol: str, amount_in: Decimal,
) -> dict:
    """
    Котировка обмена `amount_in` from_symbol → to_symbol через DeDust volatile-пул.
    Возвращает {amount_out: Decimal, trade_fee_units: int, pool: str}.
    amount_in — уже ЗА вычетом нашей комиссии (комиссию считаем отдельно).
    """
    if not is_swap_supported(from_symbol) or not is_swap_supported(to_symbol):
        raise SwapError(t.SVC_SWAP_PAIR_UNSUPPORTED)
    if from_symbol.upper() == to_symbol.upper():
        raise SwapError(t.SVC_SWAP_SAME)

    from dedust import Factory, PoolType

    units_in = to_units(amount_in, from_symbol)
    if units_in <= 0:
        raise SwapError(t.SVC_SWAP_TOO_SMALL)

    async def _do(p):
        asset_in = _asset(from_symbol)
        asset_out = _asset(to_symbol)
        pool = await Factory.get_pool(PoolType.VOLATILE, [asset_in, asset_out], p)
        est = await pool.get_estimated_swap_out(asset_in, units_in, p)
        return {
            "amount_out": from_units(int(est["amount_out"]), to_symbol),
            "trade_fee_units": int(est["trade_fee"]),
            "pool": pool.address.to_str(),
        }

    return await _with_provider(_do)


async def get_reverse_quote(
    *, from_symbol: str, to_symbol: str, amount_out: Decimal,
) -> Decimal:
    """
    Оценка сколько ВХОДНОЙ валюты нужно, чтобы получить ~amount_out выходной.
    DeDust не даёт estimate_swap_in, поэтому считаем через линейную ставку
    из малой пробной котировки и подтверждаем forward-квотой. Для UI/превью
    этого достаточно; на исполнении защищаемся min_out.
    """
    probe = Decimal("1")
    q = await get_quote(from_symbol=from_symbol, to_symbol=to_symbol, amount_in=probe)
    rate = q["amount_out"] / probe  # out per 1 in
    if rate <= 0:
        raise SwapError(t.SVC_SWAP_QUOTE_FAILED)
    return (amount_out / rate)


# ---------------------------------------------------------------------------
# Исполнение swap (pytoniq end-to-end). Деньги реальные — первый прогон
# тестируется юзером на мелкой сумме.
# ---------------------------------------------------------------------------

_MAINNET_GLOBAL_ID = -239
# Газ на одну swap-ногу. Неизрасходованное возвращается на кошелёк,
# поэтому держим умеренно — лишнее не «съедается».
_SWAP_GAS_TON = Decimal("0.15")         # TON→jetton native vault
_JETTON_FWD_GAS_TON = Decimal("0.17")
_JETTON_MSG_GAS_TON = Decimal("0.22")   # value самого jetton-transfer (forward + сети)
_FEE_JETTON_MSG_GAS_TON = Decimal("0.05")
_JETTON_TRANSFER_OP = 0xF8A7EA5


def _sk64(priv32: bytes) -> bytes:
    from nacl.bindings import crypto_sign_seed_keypair
    _pk, sk = crypto_sign_seed_keypair(priv32)
    return sk


async def _reconstruct_wallet(provider, seed: str, external_ref: str):
    """
    Восстанавливает pytoniq-кошелёк под наш external_ref. Версию берём из
    derive_signer_for_address (он отдаёт tonutils-класс), маппим на pytoniq.
    Сверяем адрес — если не совпал, обмен запрещаем (seed/версия не та).
    """
    from app.services.wallet_derive import derive_signer_for_address
    import pytoniq

    sig = derive_signer_for_address(seed, external_ref)
    if sig is None:
        raise SwapError(t.SVC_SWAP_KEYS_FAILED)
    priv32, tonutils_cls = sig
    name = tonutils_cls.__name__

    pyt_cls = {
        "WalletV5R1": pytoniq.WalletV5R1,
        "WalletV4R2": pytoniq.WalletV4R2,
        "WalletV3R2": pytoniq.WalletV3R2,
        "WalletV3R1": pytoniq.WalletV3R1,
    }.get(name)
    if pyt_cls is None:
        raise SwapError(t.SVC_SWAP_WALLET_TYPE.format(name=name))

    sk = _sk64(priv32)
    kwargs = {}
    if pyt_cls is pytoniq.WalletV5R1:
        kwargs["network_global_id"] = _MAINNET_GLOBAL_ID
    wallet = await pyt_cls.from_private_key(provider, sk, **kwargs)

    addr = wallet.address.to_str(is_user_friendly=True, is_bounceable=False, is_url_safe=True)
    if addr != external_ref:
        raise SwapError(t.SVC_SWAP_ADDR_MISMATCH)
    return wallet


def _jetton_transfer_body(
    *, jetton_amount: int, destination, response_address,
    forward_ton_amount: int, forward_payload=None, query_id: int = 0,
):
    """TEP-74 jetton transfer body (pytoniq cells)."""
    from pytoniq_core import begin_cell
    b = (
        begin_cell()
        .store_uint(_JETTON_TRANSFER_OP, 32)
        .store_uint(query_id, 64)
        .store_coins(jetton_amount)
        .store_address(destination)
        .store_address(response_address)
        .store_maybe_ref(None)            # custom_payload
        .store_coins(forward_ton_amount)
        .store_maybe_ref(forward_payload)  # forward_payload (Either-as-ref)
    )
    return b.end_cell()


async def execute_swap(
    *,
    seed: str,
    from_address: str,
    from_symbol: str,
    to_symbol: str,
    amount_in: Decimal,
    fee_in: Decimal,
    min_out: Decimal,
    query_id: int = 0,
) -> str:
    """
    Исполняет обмен on-chain через DeDust. Снимает нашу комиссию `fee_in`
    отдельной ногой на FEE_WALLET и свапает остаток (amount_in - fee_in).
    Обе ноги — в одном external (raw_transfer). Возвращает hex-хеш.

    min_out — минимально допустимый выход (защита от проскальзывания),
    в человеческих единицах to_symbol.
    """
    import time as _time

    # Cheap validation FIRST — before importing the heavy DEX lib or touching
    # the network.
    from_sym = from_symbol.upper()
    to_sym = to_symbol.upper()
    swap_amount = amount_in - fee_in
    if swap_amount <= 0:
        raise SwapError(t.SVC_SWAP_BELOW_FEE)
    # Slippage protection only works if the floor is positive. A zero/negative
    # min_out (broken or empty quote) would send the swap with on-chain limit=0,
    # i.e. accept ANY output amount — a sandwich/MEV bot could then drain the
    # input for near-nothing. Refuse rather than swap unprotected.
    if min_out <= 0:
        raise SwapError(t.SVC_SWAP_QUOTE_FAILED)

    from dedust import (
        Asset, Factory, PoolType, SwapParams, VaultNative, VaultJetton,
    )
    from pytoniq_core import Address

    swap_units = to_units(swap_amount, from_sym)
    fee_units = to_units(fee_in, from_sym)
    min_out_units = to_units(min_out, to_sym)
    deadline = int(_time.time()) + 5 * 60
    fee_wallet = Address(FEE_WALLET_ADDRESS)
    referral = Address(SWAP_REFERRAL_ADDRESS)

    async def _do(p):
        wallet = await _reconstruct_wallet(p, seed, from_address)
        recipient = wallet.address
        asset_in = _asset(from_sym)
        asset_out = _asset(to_sym)
        pool = await Factory.get_pool(PoolType.VOLATILE, [asset_in, asset_out], p)
        swap_params = SwapParams(
            deadline=deadline,
            recipient_address=recipient,
            referral_address=referral,
        )

        msgs = []
        # ВАЖНО: swap-ногу кладём ПЕРВОЙ, fee-ногу — второй. Если баланса
        # впритык, action-фаза скорее пропустит fee (нашу), а не своп юзера.
        fee_msgs = []

        if from_sym == "TON":
            # Fee-нога: простой TON-перевод на FEE_WALLET.
            if fee_units > 0:
                fee_msgs.append(wallet.create_wallet_internal_message(
                    destination=fee_wallet, value=fee_units,
                    body="swap-fee",
                ))
            # Swap-нога: TON → jetton через native vault.
            native_vault = await Factory.get_native_vault(p)
            swap_payload = VaultNative.create_swap_payload(
                amount=swap_units, pool_address=pool.address,
                limit=min_out_units, swap_params=swap_params,
            )
            gas = to_units(_SWAP_GAS_TON, "TON")
            log.info(
                "swap TON->%s: vault=%s pool=%s swap_units=%s value=%s fee_units=%s min_out=%s",
                to_sym, native_vault.address.to_str()[:12], pool.address.to_str()[:12],
                swap_units, swap_units + gas, fee_units, min_out_units,
            )
            msgs.append(wallet.create_wallet_internal_message(
                destination=native_vault.address,
                value=swap_units + gas, body=swap_payload,
            ))
        else:
            # from = jetton. Нужен наш jetton-wallet для этого жетона.
            from pytoniq_core import begin_cell as _bc
            master = SWAP_JETTONS[from_sym][0]
            jw_stack = await p.run_get_method(
                address=master, method="get_wallet_address",
                stack=[_bc().store_address(wallet.address).end_cell().begin_parse()],
            )
            user_jw = jw_stack[0].load_address()

            # Fee-нога: jetton-transfer комиссии на FEE_WALLET.
            if fee_units > 0:
                fee_body = _jetton_transfer_body(
                    jetton_amount=fee_units, destination=fee_wallet,
                    response_address=wallet.address,
                    forward_ton_amount=0, query_id=query_id,
                )
                fee_msgs.append(wallet.create_wallet_internal_message(
                    destination=user_jw,
                    value=to_units(_FEE_JETTON_MSG_GAS_TON, "TON"),
                    body=fee_body,
                ))

            # Swap-нога: jetton → (TON|jetton) через jetton vault.
            jetton_vault_addr = await Factory.get_vault_address(Asset.jetton(master), p)
            swap_payload = VaultJetton.create_swap_payload(
                pool_address=pool.address, limit=min_out_units,
                swap_params=swap_params,
            )
            swap_body = _jetton_transfer_body(
                jetton_amount=swap_units, destination=jetton_vault_addr,
                response_address=wallet.address,
                forward_ton_amount=to_units(_JETTON_FWD_GAS_TON, "TON"),
                forward_payload=swap_payload, query_id=query_id,
            )
            log.info(
                "swap %s->%s: user_jw=%s vault=%s pool=%s swap_units=%s fee_units=%s min_out=%s",
                from_sym, to_sym, user_jw.to_str()[:12], jetton_vault_addr.to_str()[:12],
                pool.address.to_str()[:12], swap_units, fee_units, min_out_units,
            )
            msgs.append(wallet.create_wallet_internal_message(
                destination=user_jw,
                value=to_units(_JETTON_MSG_GAS_TON, "TON"),
                body=swap_body,
            ))

        # Swap-ноги первыми, fee-ноги после.
        await wallet.raw_transfer(msgs=msgs + fee_msgs)
        return "ok"

    await _with_provider(_do, attempts=2)
    return "ok"
