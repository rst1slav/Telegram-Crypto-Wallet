"""
P2P смарт-контракт-эскроу (новая схема, заменяет кастодиальный p2p_escrow_service).

Каждая сделка = отдельный экземпляр контракта `Escrow` (contracts/escrow.tact),
адрес которого детерминированно вычисляется из параметров сделки — поэтому
бэкенд знает адрес заранее и проверяет фандинг on-chain до активации сделки.
Средства лежат в логике контракта (нативный TON на его балансе либо джеттоны на
СОБСТВЕННОМ jetton-кошельке контракта), а не кучей на одном hot-кошельке.

Модель управления: единственный контроллер (арбитр) — наш кошелёк
(P2P_CONTRACT_CONTROLLER_*), только он шлёт release/refund/resolve/set-wallet.
Это НЕ криптографический 2-of-3 (бот держит все ключи) — выигрыш в изоляции
средств и аудируемости, см. план. Комиссия: продавец депонирует amount+fee,
покупатель получает amount, fee → FEE_WALLET_ADDRESS.

Раскладка init-data cell байт-в-байт повторяет вывод Tact-компилятора (см.
contracts/README.md и проверку паритета адресов). Код контракта грузится из
скомпилированного BOC (P2P_ESCROW_CODE_PATH).

Требует запущенного контроллер-кошелька с TON на газ. keyed_lock/сериализацию
по сделке обеспечивает вызывающий (p2p_market), как и в старой схеме.
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal
from functools import lru_cache

from app.config import get_settings
from app.services import p2p_service
from app.services.send_service import FEE_WALLET_ADDRESS

log = logging.getLogger(__name__)

# Опкоды сообщений контракта (совпадают с message(...) в escrow.tact).
OP_RELEASE = 0x9A01
OP_REFUND = 0x9A02
OP_RESOLVE = 0x9A03
OP_SET_JETTON_WALLET = 0x9A04

# Комиссия сервиса в bps (100 = 1%). Берём из единого источника P2P_SELL_FEE_PCT.
FEE_BPS = int(p2p_service.P2P_SELL_FEE_PCT * Decimal(10000))

# Газ-бюджеты (TON). Излишек по TON-пути сметается обратно продавцу при релизе;
# по джеттон-пути покрывает деплой + 2 jetton-ноги (forward + деплой кошельков).
GAS_TON_DEPLOY_FUND = Decimal("0.1")
GAS_JETTON_DEPLOY = Decimal("0.3")
GAS_OP = Decimal("0.05")

_NANO = Decimal(10) ** 9


# ---------------------------------------------------------------------------
# Конфиг / загрузка кода
# ---------------------------------------------------------------------------

def _cfg() -> tuple[str, str]:
    s = get_settings()
    return (
        (s.p2p_contract_controller_seed or "").strip(),
        (s.p2p_contract_controller_address or "").strip(),
    )


def is_configured() -> bool:
    seed, addr = _cfg()
    return bool(seed and addr and _code_cell() is not None)


def controller_address() -> str:
    return _cfg()[1]


@lru_cache(maxsize=1)
def _code_cell():
    """Скомпилированный код контракта (Cell). None, если BOC не найден."""
    from pytoniq_core import Cell
    path = get_settings().p2p_escrow_code_path or "app/services/p2p_escrow.code.boc"
    try:
        with open(path, "rb") as f:
            return Cell.one_from_boc(f.read())
    except Exception as exc:  # noqa: BLE001
        log.warning("p2p contract: code BOC not loaded from %s: %s", path, exc)
        return None


def _network_id():
    from ton_core.contrib.types import NetworkGlobalID
    return NetworkGlobalID.TESTNET if get_settings().p2p_contract_testnet else NetworkGlobalID.MAINNET


def _make_client():
    from tonutils.clients import LiteBalancer
    return LiteBalancer.from_network_config(
        _network_id(), request_timeout=15.0, client_request_timeout=5.0,
    )


# ---------------------------------------------------------------------------
# Единицы измерения
# ---------------------------------------------------------------------------

def amount_raw(symbol: str, amount: Decimal, decimals: int | None) -> int:
    """Сумма в минимальных единицах актива (nanoTON для TON, units для джеттона)."""
    if (symbol or "").upper() == "TON":
        return int((amount * _NANO).to_integral_value())
    d = 9 if decimals is None else decimals
    return int((amount * (Decimal(10) ** d)).to_integral_value())


def fee_raw(amt_raw: int) -> int:
    return amt_raw * FEE_BPS // 10000


def deposit_raw(amt_raw: int) -> int:
    """Сколько депонирует продавец: сумма покупателю + комиссия."""
    return amt_raw + fee_raw(amt_raw)


# ---------------------------------------------------------------------------
# Сборка StateInit / адреса (раскладка идентична Tact, проверено паритетом)
# ---------------------------------------------------------------------------

def _build_data(*, buyer: str, seller: str, trade_id: int, amt_raw: int,
                is_ton: bool, jetton_master: str | None):
    from pytoniq_core import begin_cell, Address
    controller = controller_address()
    jm = Address(jetton_master) if jetton_master else None
    c2 = (begin_cell()
          .store_int(amt_raw, 257)
          .store_bit(is_ton)
          .store_address(jm)
          .end_cell())
    c1 = (begin_cell()
          .store_address(Address(FEE_WALLET_ADDRESS))
          .store_int(trade_id, 257)
          .store_int(FEE_BPS, 257)
          .store_ref(c2)
          .end_cell())
    return (begin_cell()
            .store_uint(0, 1)  # Tact lazy-init flag
            .store_address(Address(controller))
            .store_address(Address(buyer))
            .store_address(Address(seller))
            .store_ref(c1)
            .end_cell())


def _state_init(*, buyer: str, seller: str, trade_id: int, amt_raw: int,
                is_ton: bool, jetton_master: str | None):
    from pytoniq_core import StateInit
    code = _code_cell()
    if code is None:
        raise RuntimeError("p2p contract: code BOC not loaded")
    data = _build_data(buyer=buyer, seller=seller, trade_id=trade_id,
                       amt_raw=amt_raw, is_ton=is_ton, jetton_master=jetton_master)
    return StateInit(code=code, data=data)


def compute_address(*, buyer: str, seller: str, trade_id: int, symbol: str,
                    amount: Decimal, decimals: int | None,
                    jetton_master: str | None = None) -> str:
    """Детерминированный адрес эскроу-контракта сделки (bounceable, wc 0)."""
    from pytoniq_core import Address
    is_ton = (symbol or "").upper() == "TON"
    amt = amount_raw(symbol, amount, decimals)
    si = _state_init(buyer=buyer, seller=seller, trade_id=trade_id, amt_raw=amt,
                     is_ton=is_ton, jetton_master=jetton_master)
    h = si.serialize().hash
    addr = Address(f"0:{h.hex()}")
    return addr.to_str(is_user_friendly=True, is_bounceable=True,
                       is_test_only=get_settings().p2p_contract_testnet)


# ---------------------------------------------------------------------------
# Тело операций
# ---------------------------------------------------------------------------

def _op_cell(opcode: int, query_id: int = 0, *, to_buyer: bool | None = None,
             wallet: str | None = None):
    from pytoniq_core import begin_cell, Address
    b = begin_cell().store_uint(opcode, 32).store_uint(query_id, 64)
    if to_buyer is not None:
        b = b.store_bit(to_buyer)
    if wallet is not None:
        b = b.store_address(Address(wallet))
    return b.end_cell()


# ---------------------------------------------------------------------------
# Транспорт (переиспользуем seqno-локи из send_service)
# ---------------------------------------------------------------------------

async def _wallet_send(*, seed: str, from_address: str, to_address: str,
                       amount_nano: int, body=None, state_init=None,
                       bounce: bool | None = None) -> str:
    """Подписать и отправить перевод (с опц. body/state_init). Возвращает hex-хеш."""
    from app.services import send_service
    from app.services.wallet_derive import derive_signer_for_address
    from ton_core.contrib.types import PrivateKey

    sig = derive_signer_for_address(seed, from_address)
    if sig is None:
        raise RuntimeError(f"p2p contract: cannot derive signer for {from_address}")
    priv32, wallet_cls = sig
    pk = PrivateKey(priv32)

    lock = send_service._lock_for(from_address)
    await lock.acquire()
    try:
        await send_service._await_seqno_settle(from_address)
        client = _make_client()
        async with client:
            wallet = wallet_cls.from_private_key(client, pk)
            ext = await wallet.transfer(
                destination=to_address, amount=amount_nano,
                body=body, state_init=state_init, bounce=bounce,
            )
            send_service._wallet_last_send_ts[from_address] = time.monotonic()
            h = getattr(ext, "normalized_hash", None)
            if isinstance(h, (bytes, bytearray)):
                h = h.hex()
            return str(h or "")
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Публичные операции жизненного цикла
# ---------------------------------------------------------------------------

async def deploy_and_fund_ton(*, seller_seed: str, seller_address: str, buyer: str,
                              trade_id: int, amount: Decimal) -> tuple[str, str]:
    """TON-путь: продавец деплоит контракт и сразу фандит (amount+fee+газ).

    Возвращает (escrow_address, tx_hash). Пустой body деплой-сообщения
    запускает receive() → funded. Бросает при провале."""
    amt = amount_raw("TON", amount, None)
    escrow = compute_address(buyer=buyer, seller=seller_address, trade_id=trade_id,
                             symbol="TON", amount=amount, decimals=None)
    si = _state_init(buyer=buyer, seller=seller_address, trade_id=trade_id,
                     amt_raw=amt, is_ton=True, jetton_master=None)
    value = deposit_raw(amt) + int((GAS_TON_DEPLOY_FUND * _NANO))
    tx = await _wallet_send(seed=seller_seed, from_address=seller_address,
                            to_address=escrow, amount_nano=value,
                            body=None, state_init=si, bounce=False)
    return escrow, tx


async def deploy_jetton(*, buyer: str, seller: str, trade_id: int,
                        symbol: str, amount: Decimal, decimals: int,
                        jetton_master: str) -> tuple[str, str]:
    """Джеттон-путь, шаг 1: контроллер деплоит контракт с газ-бюджетом на ноги.

    Возвращает (escrow_address, tx_hash)."""
    seed, ctrl = _cfg()
    amt = amount_raw(symbol, amount, decimals)
    escrow = compute_address(buyer=buyer, seller=seller, trade_id=trade_id,
                             symbol=symbol, amount=amount, decimals=decimals,
                             jetton_master=jetton_master)
    si = _state_init(buyer=buyer, seller=seller, trade_id=trade_id, amt_raw=amt,
                     is_ton=False, jetton_master=jetton_master)
    value = int(GAS_JETTON_DEPLOY * _NANO)
    tx = await _wallet_send(seed=seed, from_address=ctrl, to_address=escrow,
                            amount_nano=value, body=None, state_init=si, bounce=False)
    return escrow, tx


async def set_jetton_wallet(*, escrow_address: str, wallet_address: str) -> str:
    """Джеттон-путь, шаг 2: контроллер фиксирует jetton-кошелёк контракта."""
    seed, ctrl = _cfg()
    body = _op_cell(OP_SET_JETTON_WALLET, wallet=wallet_address)
    return await _wallet_send(seed=seed, from_address=ctrl, to_address=escrow_address,
                              amount_nano=int(GAS_OP * _NANO), body=body, bounce=True)


async def compute_jetton_wallet(*, jetton_master: str, escrow_address: str) -> str:
    """Адрес jetton-кошелька, принадлежащего эскроу-контракту (get-метод мастера)."""
    from tonutils.contracts.jetton.methods import get_wallet_address_get_method
    from pytoniq_core import Address
    client = _make_client()
    async with client:
        addr = await get_wallet_address_get_method(
            client, Address(jetton_master), Address(escrow_address))
    return addr.to_str(is_user_friendly=True, is_bounceable=True,
                       is_test_only=get_settings().p2p_contract_testnet)


async def release(*, escrow_address: str) -> str:
    """Контроллер: релиз (amount → покупатель, fee → fee-кошелёк)."""
    seed, ctrl = _cfg()
    body = _op_cell(OP_RELEASE)
    return await _wallet_send(seed=seed, from_address=ctrl, to_address=escrow_address,
                              amount_nano=int(GAS_OP * _NANO), body=body, bounce=True)


async def refund(*, escrow_address: str) -> str:
    """Контроллер: возврат всего депозита продавцу (без комиссии)."""
    seed, ctrl = _cfg()
    body = _op_cell(OP_REFUND)
    return await _wallet_send(seed=seed, from_address=ctrl, to_address=escrow_address,
                              amount_nano=int(GAS_OP * _NANO), body=body, bounce=True)


async def resolve(*, escrow_address: str, to_buyer: bool) -> str:
    """Контроллер (арбитраж спора): исход в пользу покупателя или продавца."""
    seed, ctrl = _cfg()
    body = _op_cell(OP_RESOLVE, to_buyer=to_buyer)
    return await _wallet_send(seed=seed, from_address=ctrl, to_address=escrow_address,
                              amount_nano=int(GAS_OP * _NANO), body=body, bounce=True)


async def status(*, escrow_address: str) -> int:
    """Статус контракта: 0 init / 1 funded / 2 settled. -1 если не задеплоен/ошибка."""
    from pytoniq_core import Address
    client = _make_client()
    try:
        async with client:
            r = await client.run_get_method(Address(escrow_address), "status", [])
        return int(r[0])
    except Exception as exc:  # noqa: BLE001
        log.warning("p2p contract: status read failed for %s: %s", escrow_address, exc)
        return -1
