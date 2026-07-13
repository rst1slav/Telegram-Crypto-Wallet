"""
Реальная отправка TON и жетонов из подключённого кошелька.

После phase-A (миграция TON-операций на pytoniq):
  • Native-путь (TON / жетон с достаточным балансом TON на газ) идёт
    через `tonutils.clients.LiteBalancer` напрямую к liteserver'ам —
    не зависим от TonAPI rate-limit'ов.
  • Gasless-путь (жетон когда у юзера < 0.1 TON) остаётся на
    `TonapiClient` — это TonAPI-specific фича (sponsor relay), у
    liteserver'ов её нет в принципе.
  • Если LiteBalancer не отвечает (публичные liteservers иногда тупят)
    — фоллбэк на TonapiClient тоже для native-пути.

Поток:
  1) Достаём seed из encrypted_secret.
  2) wallet_derive.derive_signer_for_address — подбирает (priv_key, class)
     из всех известных схем (BIP39+SLIP-0010 / tonsdk native + W5R1..V3R1),
     которые дают сохранённый external_ref.
  3) Создаём wallet через выбранный client и зовём transfer_message /
     batch_transfer_message / gasless_send.
  4) Возвращаем нормализованный hex-хеш внешнего сообщения.
"""

from __future__ import annotations

import logging
from app.localization import t
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)

# Mainnet master адреса для жетонов которые умеем отправлять.
JETTON_MASTERS: dict[str, tuple[str, int]] = {
    # symbol → (master_address, decimals)
    "USDT": ("EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs", 6),
    "USDC": ("EQB-MPwrd1G6WKNkLz_VnV6WqBDd142KMQv-g1O-8QUA3728", 6),
    "NOT":  ("EQAvlWFDxGF2lXm67y4yzC17wYKD9A0guwPkMs1gOsM__NOT", 9),
}

# Кошелёк сервиса — сюда уходит комиссия каждым batch-переводом.
FEE_WALLET_ADDRESS = "UQCtzdgIU-KmAY62L3Sis-EjHExNNTtmyeeQbTt7GCAZGfNx"


class SendError(Exception):
    pass


# === Сериализация отправок по seqno (per-wallet) ===
# У TON-кошелька один seqno: две одновременные отправки с ОДНОГО адреса
# конфликтуют (вторая берёт устаревший seqno и падает). Особенно критично для
# служебных кошельков (treasury чеков, escrow P2P, gas-sponsor, реф-выплаты),
# через которые идёт МНОГО отправок при всплесках. Решение:
#   • per-address asyncio.Lock — никакие две отправки с одного адреса не
#     выполняются одновременно;
#   • «расстановка» (settle): seqno on-chain обновляется ~через блок (~5с),
#     поэтому если предыдущая отправка с этого адреса была недавно — ждём
#     остаток SEQNO_SETTLE_SEC перед чтением seqno. Для одиночных пользовательских
#     отправок (предыдущей не было) задержки НЕТ — платят только подряд идущие
#     отправки с одного кошелька (ровно случай коллизии).
import time as _time_mod

_wallet_send_locks: dict[str, "asyncio_lib.Lock"] = {}
_wallet_last_send_ts: dict[str, float] = {}
SEQNO_SETTLE_SEC = 6.0

import asyncio as asyncio_lib


def _lock_for(address: str) -> "asyncio_lib.Lock":
    lk = _wallet_send_locks.get(address)
    if lk is None:
        lk = asyncio_lib.Lock()
        _wallet_send_locks[address] = lk
    return lk


async def _await_seqno_settle(address: str) -> None:
    """Если с этого адреса недавно отправляли — ждём, пока seqno on-chain
    успеет обновиться, чтобы следующая отправка не взяла устаревший."""
    last = _wallet_last_send_ts.get(address, 0.0)
    elapsed = _time_mod.monotonic() - last
    if 0 <= elapsed < SEQNO_SETTLE_SEC:
        await asyncio_lib.sleep(SEQNO_SETTLE_SEC - elapsed)


# ---------------------------------------------------------------------------
# Спонсор газа: докидывает микро-TON на адрес юзера, когда не хватает на
# сетевой газ. Включается только если в .env заданы GAS_SPONSOR_SEED и
# GAS_SPONSOR_ADDRESS — иначе функции — no-op, поведение как раньше.
# ---------------------------------------------------------------------------

def _sponsor_pool() -> list[tuple[str, str]]:
    """Список (seed, address) спонсорских кошельков. Пул: GAS_SPONSOR_SEEDS /
    GAS_SPONSOR_ADDRESSES (через запятую, парами по индексу). Фолбэк —
    одиночный GAS_SPONSOR_SEED / GAS_SPONSOR_ADDRESS."""
    from app.config import get_settings
    s = get_settings()
    seeds = [x.strip() for x in (getattr(s, "gas_sponsor_seeds", "") or "").split(",") if x.strip()]
    addrs = [x.strip() for x in (getattr(s, "gas_sponsor_addresses", "") or "").split(",") if x.strip()]
    pool = [(sd, ad) for sd, ad in zip(seeds, addrs)]
    if not pool:
        sd = (s.gas_sponsor_seed or "").strip()
        ad = (s.gas_sponsor_address or "").strip()
        if sd and ad:
            pool = [(sd, ad)]
    return pool


_sponsor_rr = 0  # round-robin курсор по пулу спонсоров


async def _sponsor_topup_ton(*, seed: str, addr: str, to_address: str, amount_nano: int) -> bool:
    """Шлёт amount_nano TON с КОНКРЕТНОГО спонсорского кошелька (seed/addr) на
    to_address. True если ушло."""
    if not seed or not addr or amount_nano <= 0:
        return False
    try:
        from app.services.wallet_derive import derive_signer_for_address
        from tonutils.clients import LiteBalancer
        from tonutils.contracts.wallet.messages import TONTransferBuilder
        from ton_core.contrib.types import NetworkGlobalID, PrivateKey
    except Exception as exc:
        log.warning("gas sponsor: deps import failed: %s", exc)
        return False
    sig = derive_signer_for_address(seed, addr)
    if sig is None:
        log.warning("gas sponsor: cannot derive signer for %s", addr)
        return False
    priv32, wallet_cls = sig
    pk = PrivateKey(priv32)
    # Сериализуем отправки с СПОНСОРСКОГО кошелька: при параллельных low-TON
    # жетон-отправках разных юзеров докидки идут с одного адреса и иначе
    # конфликтуют по seqno.
    _sp_lock = _lock_for(addr)
    await _sp_lock.acquire()
    try:
        await _await_seqno_settle(addr)
        client = LiteBalancer.from_network_config(
            NetworkGlobalID.MAINNET, request_timeout=10.0, client_request_timeout=4.0,
        )
        async with client:
            wallet = wallet_cls.from_private_key(client, pk)
            await wallet.refresh()
            bal = int(getattr(wallet.info, "balance", 0) or 0)
            if bal < amount_nano + 20_000_000:
                log.warning("gas sponsor: low balance %s < topup %s", bal, amount_nano)
                return False
            await wallet.transfer_message(TONTransferBuilder(
                destination=to_address, amount=amount_nano, body=None,
            ))
            _wallet_last_send_ts[addr] = _time_mod.monotonic()
            log.info("gas sponsor: sent %s nano TON to %s", amount_nano, to_address)
            # Учёт расхода: докид газа спонсором (TON → USD).
            try:
                from app.services.fee_ledger_service import expense as _fl_expense
                from app.services.ton_service import TonService as _TS
                _tp = await _TS().ton_price_usd()
                if _tp:
                    await _fl_expense(
                        "gas", (Decimal(amount_nano) / Decimal(10 ** 9)) * _tp,
                        note="sponsor",
                    )
            except Exception:
                pass
            return True
    except Exception as exc:
        log.warning("gas sponsor: topup failed: %s", exc)
        return False
    finally:
        _sp_lock.release()


async def _maybe_sponsor_gas(*, wallet, to_address: str, need_nano: int, deficit_nano: int) -> bool:
    """Докинуть газ спонсором и дождаться зачисления. True если баланса хватило."""
    import asyncio as _aio_s
    pool = _sponsor_pool()
    if not pool:
        return False
    # Докидываем ТОЛЬКО недостающий газ — РОВНО дефицит, без фиксированного
    # минимума (GAS_SPONSOR_TOPUP_TON / 0.05). Из-за прежнего флора max(0.05, …)
    # бот слал больше, чем реально нужно: излишек оседал у юзера настоящим TON,
    # он его выводил и повторял операцию (в т.ч. создание чека) → бесконечный
    # «фарм». Дефицит доводит баланс ровно до need = сумма_перевода + газ-резерв
    # (резерв и так с запасом), поэтому транзакции хватает, а лишнего не остаётся.
    topup = int(deficit_nano)
    # Предохранитель: спонсор покрывает ТОЛЬКО газ. Если «дефицит» больше
    # разумного газа — значит юзеру не хватает на саму СУММУ перевода, а не на
    # газ; тогда НЕ спонсируем, иначе бот раздавал бы реальные деньги на сам
    # перевод (а не на сетевую комиссию).
    if topup <= 0 or topup > 150_000_000:  # > 0.15 TON — это уже не газ
        log.warning("gas sponsor: deficit %s nano beyond gas range — skip", topup)
        return False
    # Round-robin по пулу спонсоров: параллелим докидки (у каждого свой seqno) и
    # пропускаем пустые кошельки — пробуем следующий, пока кто-то не отправит.
    global _sponsor_rr
    n = len(pool)
    sent = False
    for k in range(n):
        seed, addr = pool[(_sponsor_rr + k) % n]
        if await _sponsor_topup_ton(seed=seed, addr=addr, to_address=to_address, amount_nano=topup):
            _sponsor_rr = (_sponsor_rr + k + 1) % n
            sent = True
            break
    if not sent:
        return False
    # Ждём зачисления (TON ~5-15с), до ~30с.
    for _ in range(20):
        await _aio_s.sleep(1.5)
        try:
            await wallet.refresh()
        except Exception:
            continue
        if int(getattr(wallet.info, "balance", 0) or 0) >= need_nano:
            return True
    return int(getattr(wallet.info, "balance", 0) or 0) >= need_nano


async def execute_transfer(
    *,
    seed_phrase: str,
    from_address: str,
    to_address: str,
    symbol: str,
    amount: Decimal,
    memo: str | None = None,
    fee_amount: Decimal | None = None,
    fee_symbol: str | None = None,
    jetton_master: str | None = None,
    jetton_decimals: int | None = None,
    allow_sponsor: bool = False,
) -> str:
    """
    Подписывает и шлёт перевод. Возвращает hex-хеш внешнего сообщения
    (его можно показать как tonviewer.com/transaction/<hash>).
    Бросает SendError с понятным текстом если что-то не вышло.
    """
    from app.services.wallet_derive import derive_signer_for_address

    sig = derive_signer_for_address(seed_phrase, from_address)
    if sig is None:
        raise SendError(
            t.SVC_SEND_KEYS_FAILED
        )
    priv32, wallet_cls = sig
    log.info("send: using %s for %s", wallet_cls.__name__, from_address)

    try:
        from tonutils.clients import LiteBalancer, TonapiClient
        from tonutils.contracts.wallet.messages import (
            JettonTransferBuilder, TONTransferBuilder,
        )
        from ton_core.contrib.types import NetworkGlobalID, PrivateKey
    except Exception as exc:
        raise SendError(t.SVC_SEND_DEPS.format(exc=exc))

    from app.services.tonapi_pool import (
        best_key as _best_tonapi_key, mark_429 as _mark_tonapi_429,
    )
    import asyncio as _aio

    # Активный TonAPI-ключ (для пометки 429 при провале refresh).
    _tonapi_key_holder: dict[str, str | None] = {"key": None}

    def _make_tonapi_client() -> "TonapiClient":
        """Fallback / gasless путь — TonAPI relay.

        Берём best_key (а не next_key): для отправки «остывающий» ключ много
        лучше, чем бесключевой запрос — он гарантированно ловит 429 free-tier.
        """
        tonapi_key = _best_tonapi_key() or ""
        _tonapi_key_holder["key"] = tonapi_key or None
        kwargs: dict[str, Any] = {
            "network": NetworkGlobalID.MAINNET,
            "rps_limit": 1,
        }
        if tonapi_key:
            kwargs["api_key"] = tonapi_key
        else:
            log.warning("send: no TonAPI key available — gasless may hit free-tier 429")
        try:
            return TonapiClient(**kwargs)
        except TypeError:
            log.warning("send: TonapiClient new kwargs unsupported")
            return TonapiClient(network=NetworkGlobalID.MAINNET)

    def _make_lite_client() -> "LiteBalancer":
        """Primary путь — публичные liteservers через global config ton.org."""
        return LiteBalancer.from_network_config(
            NetworkGlobalID.MAINNET,
            # liteservers иногда тупят; пусть failover'ит быстрее.
            request_timeout=10.0,
            client_request_timeout=4.0,
        )

    async def _refresh_with_retries(wallet, label: str) -> bool:
        for attempt in range(3):
            try:
                await wallet.refresh()
                log.info(
                    "send: wallet %s (%s) state=%s balance=%s attempt=%d",
                    wallet.address, label, wallet.state, wallet.info.balance, attempt,
                )
                return True
            except Exception as exc:
                # На 429 — кладём ключ в cooldown, чтобы пул ротировал его для
                # других потребителей (read-path/следующий send).
                if "429" in repr(exc) and label == "tonapi":
                    _mark_tonapi_429(_tonapi_key_holder.get("key"))
                log.warning(
                    "send: %s wallet.refresh attempt %d failed: %r",
                    label, attempt, exc,
                )
                await _aio.sleep(0.5 + attempt * 0.5)
        return False

    pk = PrivateKey(priv32)
    sym = (symbol or "").upper()
    is_jetton = sym != "TON"

    # === Этап 1: refresh через LiteBalancer чтобы узнать баланс и выбрать
    # путь. Если liteservers не отвечают — fallback на TonAPI здесь же. ===
    initial_client = _make_lite_client()
    used_tonapi = False
    try:
        async with initial_client:
            wallet = wallet_cls.from_private_key(initial_client, pk)
            if not await _refresh_with_retries(wallet, "liteserver"):
                raise RuntimeError("liteserver refresh failed")
            ton_balance_nano = int(getattr(wallet.info, "balance", 0) or 0)
    except Exception as exc:
        log.warning("send: liteserver refresh failed (%s) — fallback TonAPI", exc)
        # Не можем читать с liteserver'ов — пробуем TonAPI и оставляем
        # его клиентом для всей операции (включая native-send).
        initial_client = _make_tonapi_client()
        used_tonapi = True
        async with initial_client:
            wallet = wallet_cls.from_private_key(initial_client, pk)
            if not await _refresh_with_retries(wallet, "tonapi"):
                raise SendError(
                    t.SVC_SEND_STATE_FAILED
                )
            ton_balance_nano = int(getattr(wallet.info, "balance", 0) or 0)

    # === Этап 2: выбираем клиента для отправки. ===
    # Gasless требует TonAPI (sponsor relay) — это TonAPI-only фича.
    # Gasless только для жетонов из relay-вайтлиста (JETTON_MASTERS). Прочие
    # жетоны идут native — там газ при нехватке покроет спонсор (если настроен),
    # а если TON у юзера хватает — отправка и так пройдёт.
    # A: gasless (TonAPI relay) ВЫПИЛЕН — все жетоны идут native-путём через
    # liteserver, а нехватку TON на сетевой газ покрывает наш gas-sponsor
    # (_maybe_sponsor_gas). TonAPI в отправке используется только если
    # liteserver не ответил на refresh (used_tonapi).
    use_tonapi_for_send = used_tonapi
    client = _make_tonapi_client() if use_tonapi_for_send else _make_lite_client()
    log.info(
        "send: client=%s (ton_balance=%s nano)",
        "TonAPI" if use_tonapi_for_send else "LiteBalancer", ton_balance_nano,
    )

    # Сериализуем отправки с ЭТОГО кошелька (per-address seqno-лок). Для
    # служебных кошельков (treasury/escrow/sponsor) это убирает коллизии seqno
    # при всплесках; для пользовательских лок не оспаривается.
    _send_lock = _lock_for(from_address)
    await _send_lock.acquire()
    try:
        await _await_seqno_settle(from_address)
        async with client:
            wallet = wallet_cls.from_private_key(client, pk)
            if not await _refresh_with_retries(
                wallet,
                "tonapi" if use_tonapi_for_send else "liteserver",
            ):
                raise SendError(
                    t.SVC_SEND_STATE_FAILED
                )
            ton_balance_nano = int(getattr(wallet.info, "balance", 0) or 0)
            # A: gasless-блок удалён — жетоны уходят native-путём ниже,
            # нехватку TON на газ покрывает gas-sponsor (_maybe_sponsor_gas).
            builders: list[Any] = []
            fee_sym = (fee_symbol or sym).upper()
            if sym == "TON":
                amount_nano = int(amount * Decimal("1000000000"))
                if amount_nano <= 0:
                    raise SendError(t.SVC_SEND_AMOUNT_POSITIVE)
                builders.append(TONTransferBuilder(
                    destination=to_address,
                    amount=amount_nano,
                    body=memo or None,
                ))
            else:
                # Master + decimals: предпочитаем то, что прислал handler
                # (на основе on-chain данных кошелька — работает для любых
                # жетонов). Хардкод JETTON_MASTERS — fallback для совместимости.
                meta = JETTON_MASTERS.get(sym)
                if jetton_master and jetton_decimals is not None:
                    master_addr = jetton_master
                    decimals = jetton_decimals
                elif meta is not None:
                    master_addr, decimals = meta
                else:
                    raise SendError(
                        t.SVC_SEND_MASTER_UNKNOWN.format(sym=sym)
                    )
                jetton_amount = int(
                    (amount * (Decimal(10) ** decimals)).to_integral_value()
                )
                if jetton_amount <= 0:
                    raise SendError(t.SVC_SEND_AMOUNT_POSITIVE)
                builders.append(JettonTransferBuilder(
                    destination=to_address,
                    jetton_amount=jetton_amount,
                    jetton_master_address=master_addr,
                    forward_payload=memo or None,
                ))

            # Fee leg на FEE_WALLET. Может быть в той же валюте что и
            # основной перевод (single-currency batch) или в TON (mixed-
            # currency batch — жетон main + TON fee leg). tonutils.batch_
            # transfer_message поддерживает оба варианта.
            if fee_amount and fee_amount > 0:
                if fee_sym == "TON":
                    fee_nano = int(fee_amount * Decimal("1000000000"))
                    if fee_nano > 0:
                        builders.append(TONTransferBuilder(
                            destination=FEE_WALLET_ADDRESS,
                            amount=fee_nano,
                            body=None,
                        ))
                else:
                    # Fee в той же валюте что и основной перевод (fee_mode
                    # 'same') — переиспользуем master_addr/decimals из
                    # основного builder'а (там уже определены либо из
                    # caller-data, либо из JETTON_MASTERS).
                    if fee_sym == sym and sym != "TON":
                        fee_master, fee_decimals = master_addr, decimals
                    else:
                        fee_meta = JETTON_MASTERS.get(fee_sym)
                        if fee_meta is None:
                            log.warning(
                                "send: fee in %s not supported, fee leg skipped",
                                fee_sym,
                            )
                            fee_master = None
                        else:
                            fee_master, fee_decimals = fee_meta
                    if fee_master:
                        fee_units = int(
                            (fee_amount * (Decimal(10) ** fee_decimals)).to_integral_value()
                        )
                        if fee_units > 0:
                            builders.append(JettonTransferBuilder(
                                destination=FEE_WALLET_ADDRESS,
                                jetton_amount=fee_units,
                                jetton_master_address=fee_master,
                                forward_payload=None,
                            ))

            # Pre-flight: если в батче ≥2 TON-перевода, у V5 wallet каждое
            # outgoing internal message съест ~0.005 TON storage/forward fee.
            # Без резерва второе сообщение (fee leg на FEE_WALLET) упадёт с
            # «out of gas» — money_main уйдёт, а fee — нет (видели на
            # практике: tonviewer показывает 2 сообщения, 2-е Failed).
            ton_outgoing_sum = sum(
                int(getattr(b, "amount", 0) or 0)
                for b in builders if type(b).__name__ == "TONTransferBuilder"
            )
            # Резерв на газ сети. Жетон-перевод (USDT/USDC/…) тратит ~0.05 TON
            # (forward + возможный деплой jetton-кошелька получателя), TON-нога —
            # ~0.01. Заниженный резерв пропускал платежи, которые потом падали
            # on-chain «out of gas». Минимум 0.02 TON.
            num_jetton_legs = sum(
                1 for b in builders if type(b).__name__ == "JettonTransferBuilder"
            )
            num_ton_legs = sum(
                1 for b in builders if type(b).__name__ == "TONTransferBuilder"
            )
            gas_reserve_nano = max(
                20_000_000,
                num_jetton_legs * 50_000_000 + num_ton_legs * 10_000_000,
            )
            need_nano = ton_outgoing_sum + gas_reserve_nano
            if need_nano > ton_balance_nano:
                log.warning(
                    "send: TON balance %s nano insufficient for outgoing %s + gas %s",
                    ton_balance_nano, ton_outgoing_sum, gas_reserve_nano,
                )
                # Газ-спонсор — ТОЛЬКО для жетон-переводов: газом нельзя
                # заплатить самим жетоном, поэтому докидка TON на сетевую
                # комиссию оправдана. Для native TON(GRAM)-перевода НЕ
                # субсидируем — юзер всегда может отправить чуть меньше, оставив
                # TON на газ; иначе бот раздавал бы граммы на КАЖДОЙ отправке.
                if is_jetton and allow_sponsor:
                    try:
                        if await _maybe_sponsor_gas(
                            wallet=wallet, to_address=from_address,
                            need_nano=need_nano, deficit_nano=need_nano - ton_balance_nano,
                        ):
                            ton_balance_nano = int(getattr(wallet.info, "balance", 0) or 0)
                            log.info("send: sponsor gas applied, balance now %s nano", ton_balance_nano)
                    except Exception as exc:
                        log.warning("send: sponsor gas attempt errored: %s", exc)
            if need_nano > ton_balance_nano:
                from app.i18n import display_ticker as _dt
                _g = _dt("TON")
                # Показываем, СКОЛЬКО ИМЕННО не хватает на сетевую комиссию
                # (дефицит), а не need/have — так юзеру понятно, сколько докинуть.
                # Это и страховка на случай, если спонсорский кошелёк пуст.
                _short = Decimal(need_nano - ton_balance_nano) / Decimal(10**9)
                raise SendError(t.SVC_SEND_GAS.format(
                    g=_g, short=_short.quantize(Decimal("0.001")),
                ))

            # Batch — обе message'и в одной внешней транзакции, атомарно.
            # Если builders ровно один (комиссии нет) — это эквивалентно
            # обычному transfer_message.
            log.info(
                "send: building %d builders, sym=%s amount=%s fee=%s",
                len(builders), sym, amount, fee_amount,
            )
            for i, b in enumerate(builders):
                dest = getattr(b, "destination", None)
                val = getattr(b, "amount", None) or getattr(b, "jetton_amount", None)
                log.info("  builder[%d] = %s dest=%s val=%s", i, type(b).__name__, dest, val)
            if len(builders) == 1:
                msg = await wallet.transfer_message(builders[0])
            else:
                msg = await wallet.batch_transfer_message(builders)
            log.info("send: external msg sent, hash=%s",
                     getattr(msg, "normalized_hash", b"").hex()
                     if isinstance(getattr(msg, "normalized_hash", None), (bytes, bytearray))
                     else None)

            # seqno израсходован — фиксируем момент, чтобы следующая отправка
            # с этого кошелька подождала обновления seqno (_await_seqno_settle).
            _wallet_last_send_ts[from_address] = _time_mod.monotonic()
            # Баланс отправителя изменился — сбрасываем кэш, чтобы юзер сразу
            # увидел свежий баланс (а не закэшированный «до отправки»).
            try:
                from app.services.ton_service import invalidate_balance_cache
                invalidate_balance_cache(from_address)
            except Exception:
                pass
            tx_hash = getattr(msg, "normalized_hash", None)
            if tx_hash is None:
                tx_hash = b""
            if isinstance(tx_hash, (bytes, bytearray)):
                tx_hash = tx_hash.hex()
            log.info("send: tx hash %s", tx_hash)
            return str(tx_hash)
    except SendError:
        raise
    except Exception as exc:
        log.exception("send failed: %s", exc)
        raise SendError(t.SVC_SEND_NET_ERROR.format(exc=exc))
    finally:
        _send_lock.release()


async def execute_batch_transfer(
    *, seed_phrase: str, from_address: str,
    items: list[dict], memo: str | None = None,
) -> str:
    """Один batch-перевод с ОДНОГО кошелька СРАЗУ многим получателям (до ~255
    нот в одном внешнем сообщении W5). Возвращает tx_hash.

    items: [{to_address, symbol, amount, jetton_master, jetton_decimals}].

    Газ берётся с самого кошелька — это для СЛУЖЕБНЫХ кошельков (treasury), он
    должен быть пополнен TON; спонсор тут НЕ подключаем. Сериализуется тем же
    per-wallet seqno-локом, что и execute_transfer. Только liteserver (без TonAPI
    fallback): при сбое вызывающий откатывается на поштучные выплаты.
    """
    from app.services.wallet_derive import derive_signer_for_address
    from app.i18n import display_ticker as _dt
    from tonutils.clients import LiteBalancer
    from tonutils.contracts.wallet.messages import (
        JettonTransferBuilder, TONTransferBuilder,
    )
    from ton_core.contrib.types import NetworkGlobalID, PrivateKey

    sig = derive_signer_for_address(seed_phrase, from_address)
    if sig is None:
        raise SendError(t.SVC_SEND_KEYS_FAILED)
    priv32, wallet_cls = sig
    pk = PrivateKey(priv32)

    builders: list[Any] = []
    num_jetton = num_ton = 0
    ton_out_nano = 0
    for it in items:
        isym = (it.get("symbol") or "").upper()
        amt = Decimal(str(it.get("amount") or 0))
        to_addr = it.get("to_address")
        if not to_addr or amt <= 0:
            continue
        if isym == "TON":
            nano = int(amt * Decimal(10 ** 9))
            if nano <= 0:
                continue
            builders.append(TONTransferBuilder(
                destination=to_addr, amount=nano, body=memo or None,
            ))
            num_ton += 1
            ton_out_nano += nano
        else:
            master = it.get("jetton_master") or (JETTON_MASTERS.get(isym) or (None, None))[0]
            dec = it.get("jetton_decimals")
            if dec is None:
                dec = (JETTON_MASTERS.get(isym) or (None, 9))[1]
            if not master:
                raise SendError(t.SVC_SEND_MASTER_UNKNOWN.format(sym=isym))
            units = int(amt * Decimal(10 ** int(dec)))
            if units <= 0:
                continue
            builders.append(JettonTransferBuilder(
                destination=to_addr, jetton_amount=units,
                jetton_master_address=master, forward_payload=memo or None,
            ))
            num_jetton += 1
    if not builders:
        return ""

    gas_reserve = num_jetton * 50_000_000 + num_ton * 10_000_000 + 20_000_000
    need_nano = ton_out_nano + gas_reserve

    lock = _lock_for(from_address)
    await lock.acquire()
    try:
        await _await_seqno_settle(from_address)
        client = LiteBalancer.from_network_config(
            NetworkGlobalID.MAINNET, request_timeout=20.0, client_request_timeout=6.0,
        )
        async with client:
            wallet = wallet_cls.from_private_key(client, pk)
            await wallet.refresh()
            bal = int(getattr(wallet.info, "balance", 0) or 0)
            if bal < need_nano:
                _short = Decimal(need_nano - bal) / Decimal(10 ** 9)
                raise SendError(t.SVC_SEND_GAS.format(
                    g=_dt("TON"), short=_short.quantize(Decimal("0.001")),
                ))
            if len(builders) == 1:
                msg = await wallet.transfer_message(builders[0])
            else:
                msg = await wallet.batch_transfer_message(builders)
            _wallet_last_send_ts[from_address] = _time_mod.monotonic()
            try:
                from app.services.ton_service import invalidate_balance_cache
                invalidate_balance_cache(from_address)
            except Exception:
                pass
            h = getattr(msg, "normalized_hash", None)
            if isinstance(h, (bytes, bytearray)):
                h = h.hex()
            log.info("batch transfer ok: %d notes from %s tx=%s",
                     len(builders), from_address, h)
            return str(h or "")
    finally:
        lock.release()
