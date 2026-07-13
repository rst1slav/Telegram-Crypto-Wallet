"""
Cheques (Чеки) — крипто-чеки с подсчётом активаций.

Жизненный цикл:
  1. create_cheque(user, currency, amount_per_activation, total_activations):
     отправляем (amount * activations) из user-кошелька на CHEQUE_TREASURY_ADDRESS.
     Если транза прошла — создаём DB-строку Cheque(status=ACTIVE).
  2. activate_cheque(slug, activator_user): проверяем что есть оставшиеся
     активации, что юзер ещё не активировал этот чек, и шлём
     amount_per_activation из treasury в основной кошелёк юзера.
     Уменьшаем remaining_activations.
  3. cancel_cheque(slug, owner): шлём remaining * amount_per_activation
     обратно автору, помечаем CANCELLED.

Treasury seed читается из env CHEQUE_TREASURY_SEED. Если переменная не
задана — модуль не падает, но любая операция вернёт ChequeError. В UI
кнопка «Чеки» работает в read-only режиме (показывает уже созданные).
"""

from __future__ import annotations

import logging
from app.localization import t
import os
import secrets
from decimal import Decimal

import asyncio

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Account, AccountType, Cheque, ChequeActivation, ChequeStatus, User,
)
from app.services.send_service import (
    JETTON_MASTERS, SendError, execute_transfer, execute_batch_transfer,
)
from app.services.keyed_lock import keyed_lock

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Батч-выплаты (#2): копим выплаты в очередь и шлём ПАЧКОЙ одним
# batch_transfer_message с treasury (до _PAYOUT_BATCH_MAX получателей в одной
# транзе вместо N отдельных). seqno расходуется раз на пачку → нет очереди по
# ~6с на каждого, пропускная способность чеков ×сотни. Очередь in-memory: при
# рестарте незаписанные выплаты остаются с payout_tx_hash=NULL в БД и их
# подхватит reconcile_pending (поштучно). Провал пачки — тоже на reconcile.
# ---------------------------------------------------------------------------

_payout_queue: "asyncio.Queue | None" = None
_PAYOUT_BATCH_MAX = 100  # < 255 (лимит W5); ограничивает и газ на пачку


def _payout_q() -> "asyncio.Queue":
    global _payout_queue
    if _payout_queue is None:
        _payout_queue = asyncio.Queue()
    return _payout_queue


def enqueue_payout(
    *, activation_id: int, to_address: str, symbol: str, amount,
    jetton_master: str | None, jetton_decimals: int | None,
) -> None:
    """Ставит выплату в очередь (sync, очередь безразмерная). Реальная отправка —
    в flush_payouts() из scheduler'а."""
    _payout_q().put_nowait({
        "activation_id": activation_id,
        "to_address": to_address,
        "symbol": symbol,
        "amount": amount,
        "jetton_master": jetton_master,
        "jetton_decimals": jetton_decimals,
    })


async def flush_payouts() -> None:
    """Сливает очередь и шлёт пачкой с treasury. Вызывается планировщиком раз
    в несколько секунд. На любой ошибке выплаты остаются payout_tx_hash=NULL →
    их доберёт reconcile_pending поштучно."""
    if not is_configured():
        return
    q = _payout_q()
    if q.empty():
        return
    batch: list[dict] = []
    while not q.empty() and len(batch) < _PAYOUT_BATCH_MAX:
        try:
            batch.append(q.get_nowait())
        except asyncio.QueueEmpty:
            break
    if not batch:
        return
    from app.db.session import SessionLocal
    items = [{
        "to_address": b["to_address"], "symbol": b["symbol"],
        "amount": b["amount"], "jetton_master": b["jetton_master"],
        "jetton_decimals": b["jetton_decimals"],
    } for b in batch]
    try:
        tx = await execute_batch_transfer(
            seed_phrase=TREASURY_SEED, from_address=TREASURY_ADDRESS,
            items=items, memo="cheque-payout",
        )
    except Exception as exc:
        log.warning(
            "cheque batch payout failed (%d items): %r — reconcile will retry",
            len(batch), exc,
        )
        return
    ids = [b["activation_id"] for b in batch]
    async with SessionLocal() as db:
        await db.execute(
            update(ChequeActivation)
            .where(ChequeActivation.id.in_(ids))
            .values(payout_tx_hash=tx or None)
        )
        await db.commit()
    log.info("cheque batch payout ok: %d items tx=%s", len(batch), tx)


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

TREASURY_ADDRESS = os.getenv("CHEQUE_TREASURY_ADDRESS", "").strip()
TREASURY_SEED = os.getenv("CHEQUE_TREASURY_SEED", "").strip()

MIN_ACTIVATION_USD = Decimal("0.02")  # минимум одной активации в USD
MAX_DESCRIPTION_LEN = 500
# Резерв TON на сетевой газ фондирования TON-чека (creator → treasury). Тем же
# значением UI режет «макс» суммы/активаций, чтобы юзер не выбрал невыгружаемую
# сумму (иначе баланс-гейт ниже даст ложный «недостаточно средств»).
TON_FUND_GAS = Decimal("0.05")


class ChequeError(Exception):
    pass


def is_configured() -> bool:
    return bool(TREASURY_ADDRESS and TREASURY_SEED)


# ---------------------------------------------------------------------------
# Slug
# ---------------------------------------------------------------------------

_SLUG_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def _new_slug(length: int = 12) -> str:
    return "".join(secrets.choice(_SLUG_ALPHABET) for _ in range(length))


async def _unique_slug(db: AsyncSession) -> str:
    for _ in range(8):
        candidate = _new_slug()
        existing = (
            await db.execute(select(Cheque.id).where(Cheque.slug == candidate))
        ).scalar_one_or_none()
        if existing is None:
            return candidate
    raise ChequeError(t.SVC_CHQ_SLUG_FAILED)


# ---------------------------------------------------------------------------
# Создание чека
# ---------------------------------------------------------------------------

async def create_cheque_record(
    db: AsyncSession,
    *,
    user: User,
    source_account: Account,
    source_seed: str,
    currency: str,
    amount_per_activation: Decimal,
    total_activations: int,
    jetton_master: str | None = None,
    jetton_decimals: int | None = None,
    creator_topic_id: int | None = None,
) -> Cheque:
    """
    Проверяет параметры и создаёт DB-запись Cheque (status ACTIVE,
    fund_tx_hash=None) БЕЗ on-chain списания. Возвращает (cheque, fund_params).
    Фондирование (source → treasury) делает `execute_cheque_funding(**fund_params)`;
    при провале — `cancel_unfunded_cheque`. Разделение даёт мгновенное создание
    чека (ссылка сразу), а списание идёт фоном.
    """
    if not is_configured():
        raise ChequeError(
            t.SVC_CHQ_TREASURY_ENV
        )
    if total_activations < 1:
        raise ChequeError(t.SVC_CHQ_MIN_ONE_ACT)
    if amount_per_activation <= 0:
        raise ChequeError(t.SVC_CHQ_AMOUNT_POSITIVE)

    sym = currency.upper()
    total_amount = (amount_per_activation * total_activations).normalize()

    # ЕДИНЫЙ гейт баланса: не создаём чек на деньги, которых нет на кошельке
    # (все пути создания — меню и инлайн — проходят через эту функцию). Берём
    # свежий on-chain баланс источника; для TON закладываем газ на перевод в
    # казну. Ошибка чтения баланса не блокирует создание (fail-open, чтобы сбой
    # TonAPI не ронял фичу) — фондирование всё равно упадёт и чек отменится.
    try:
        from app.bot.handlers.profile import _fetch_wallet_coins as _fwc
        _coins, _ = await asyncio.wait_for(_fwc(source_account), timeout=12)
        _match = next(
            (cc for cc in _coins if (cc.get("symbol") or "").upper() == sym),
            None,
        )
        # Монеты нет в ответе → это НЕ нулевой баланс, а неизвестный: TonAPI мог
        # ответить 429, и тогда список жетонов приходит пустым (liteserver-
        # фолбэк есть только для стейблов). Считать это нулём — ложный отказ,
        # поэтому fail-open, как и при исключении.
        if _match is None:
            log.warning(
                "cheque create: balance precheck skipped (%s absent from coins)", sym,
            )
        else:
            _bal = Decimal(str(_match["amount"]))
            _need = total_amount + (TON_FUND_GAS if sym == "TON" else Decimal("0"))
            if _bal < _need:
                raise ChequeError(t.SVC_CHQ_INSUFFICIENT)
    except ChequeError:
        raise
    except Exception:  # noqa: BLE001 — сбой чтения баланса не должен ронять создание
        log.warning("cheque create: balance precheck skipped (fetch failed)")

    # Жетон-параметры: используем переданные, иначе ищем в JETTON_MASTERS.
    if sym != "TON":
        if not jetton_master:
            meta = JETTON_MASTERS.get(sym)
            if meta:
                jetton_master, jetton_decimals = meta
        if not jetton_master:
            raise ChequeError(t.SVC_CHQ_JETTON_UNSUPPORTED.format(sym=sym))
    if jetton_decimals is None:
        jetton_decimals = 6 if sym in {"USDT", "USDC"} else 9

    # Создаём DB-строку сразу (fund_tx_hash проставится после фондирования).
    slug = await _unique_slug(db)
    cheque = Cheque(
        slug=slug,
        creator_user_id=user.id,
        currency=sym,
        jetton_master=jetton_master,
        jetton_decimals=int(jetton_decimals),
        amount_per_activation=amount_per_activation,
        total_activations=total_activations,
        remaining_activations=total_activations,
        status=ChequeStatus.ACTIVE,
        fund_tx_hash=None,
        creator_topic_id=creator_topic_id,
    )
    db.add(cheque)
    await db.commit()
    await db.refresh(cheque)
    fund_params = {
        "source_seed": source_seed,
        "from_address": source_account.external_ref,
        "symbol": sym,
        "amount": total_amount,
        "jetton_master": jetton_master,
        "jetton_decimals": jetton_decimals,
    }
    log.info(
        "cheque record: id=%s slug=%s user=%s %s %s × %d",
        cheque.id, slug, user.id, amount_per_activation, sym, total_activations,
    )
    return cheque, fund_params


async def execute_cheque_funding(
    *, source_seed: str, from_address: str, symbol: str, amount,
    jetton_master: str | None, jetton_decimals: int | None,
) -> str:
    """On-chain фондирование чека: создатель → treasury. Возвращает tx_hash."""
    tx_hash = await execute_transfer(
        seed_phrase=source_seed,
        from_address=from_address,
        to_address=TREASURY_ADDRESS,
        symbol=symbol,
        amount=amount,
        memo="cheque-fund",
        fee_amount=Decimal("0"),
        fee_symbol=None,
        jetton_master=jetton_master if symbol != "TON" else None,
        jetton_decimals=jetton_decimals if symbol != "TON" else None,
        allow_sponsor=True,  # чеки — газ-спонсор разрешён
    )
    return tx_hash or ""


async def mark_cheque_funded(
    db: AsyncSession, *, cheque_id: int, tx_hash: str | None,
) -> None:
    cheque = (
        await db.execute(select(Cheque).where(Cheque.id == cheque_id))
    ).scalar_one_or_none()
    if cheque is not None:
        cheque.fund_tx_hash = tx_hash or None
        await db.commit()


async def cancel_unfunded_cheque(db: AsyncSession, *, cheque_id: int) -> None:
    """Фондирование не прошло → деактивируем чек, чтобы его нельзя было активировать."""
    cheque = (
        await db.execute(select(Cheque).where(Cheque.id == cheque_id))
    ).scalar_one_or_none()
    if cheque is not None:
        cheque.status = ChequeStatus.CANCELLED
        await db.commit()


async def create_cheque(
    db: AsyncSession,
    *,
    user: User,
    source_account: Account,
    source_seed: str,
    currency: str,
    amount_per_activation: Decimal,
    total_activations: int,
    jetton_master: str | None = None,
    jetton_decimals: int | None = None,
    creator_topic_id: int | None = None,
) -> Cheque:
    """Синхронное создание чека (запись + фондирование). Оставлено для
    обратной совместимости; «быстрый» путь в handler'е фондирует фоном."""
    cheque, fund_params = await create_cheque_record(
        db, user=user, source_account=source_account, source_seed=source_seed,
        currency=currency, amount_per_activation=amount_per_activation,
        total_activations=total_activations, jetton_master=jetton_master,
        jetton_decimals=jetton_decimals, creator_topic_id=creator_topic_id,
    )
    try:
        tx_hash = await execute_cheque_funding(**fund_params)
    except SendError as exc:
        await cancel_unfunded_cheque(db, cheque_id=cheque.id)
        raise ChequeError(t.SVC_CHQ_CHARGE_FAILED.format(exc=exc))
    await mark_cheque_funded(db, cheque_id=cheque.id, tx_hash=tx_hash)
    await db.refresh(cheque)
    return cheque


# ---------------------------------------------------------------------------
# Активация
# ---------------------------------------------------------------------------

async def reserve_activation(
    db: AsyncSession,
    *,
    slug: str,
    activator: User,
    is_premium: bool = False,
    activator_username: str | None = None,
    password_attempt: str | None = None,
    bot=None,
    recipient_account: Account | None = None,
) -> tuple[Cheque, ChequeActivation, str, dict]:
    """
    Проводит ВСЕ проверки и резервирует слот активации (декремент счётчика +
    строка ChequeActivation), НЕ выполняя on-chain выплату. Возвращает
    (cheque, activation, recipient_address, payout_params). Бросает
    ChequeError при любой неуспешной проверке.

    Выплату делает отдельно `execute_cheque_payout(**payout_params)`; при её
    провале нужно откатить через `rollback_activation`. Такое разделение даёт
    «оптимистичную» активацию: показать карточку мгновенно, а перевод — фоном.
    """
    if not is_configured():
        raise ChequeError(t.SVC_CHQ_TREASURY)

    cheque = (
        await db.execute(select(Cheque).where(Cheque.slug == slug))
    ).scalar_one_or_none()
    if cheque is None:
        raise ChequeError(t.SVC_CHQ_NOT_FOUND)
    if cheque.status != ChequeStatus.ACTIVE:
        raise ChequeError(t.SVC_CHQ_INACTIVE)
    # КРИТИЧНО: не выплачивать, пока создатель реально не оплатил чек
    # (creator → treasury). Чек создаётся оптимистично со status=ACTIVE и
    # fund_tx_hash=None, а списание идёт фоном. Без этой проверки активатор
    # получал бы выплату из казны до/без списания с создателя (утечка средств).
    if cheque.fund_tx_hash is None:
        raise ChequeError(t.SVC_CHQ_NOT_FUNDED_YET)
    if cheque.remaining_activations <= 0:
        raise ChequeError(t.SVC_CHQ_DEPLETED)
    if cheque.creator_user_id == activator.id:
        raise ChequeError(t.SVC_CHQ_OWN)

    # Pin-гейт (только для одно-активационных чеков, закреплённых за юзером).
    if cheque.pinned_username:
        if (activator_username or "").lower() != cheque.pinned_username.lower():
            raise ChequeError(t.SVC_CHQ_PINNED_OTHER)

    # Premium-гейт.
    if cheque.require_premium and not is_premium:
        raise ChequeError(
            t.SVC_CHQ_PREMIUM_ONLY
        )
    # Referral-гейт: активатор должен быть рефералом автора чека
    # (пришёл в бота по его реф-ссылке).
    if cheque.require_referral:
        if activator.referred_by_user_id != cheque.creator_user_id:
            raise ChequeError(t.SVC_CHQ_REFERRAL_ONLY)
    # Rating-гейт убран: Bot API не выдаёт user-уровень/звёзды.

    # Channel-subs-гейт.
    if cheque.sub_channels_json:
        import json
        try:
            channels = json.loads(cheque.sub_channels_json) or []
        except Exception:
            channels = []
        if channels and bot is not None:
            send_link = bool(getattr(cheque, "sub_send_link", True))
            missing = []  # list of (name, link|None)
            for ch in channels:
                ch_id = ch.get("id"); ch_name = ch.get("name") or str(ch_id)
                if ch_id is None:
                    continue
                # Ссылка: сохранённая → username → пробуем сгенерить invite.
                ch_link = ch.get("link")
                if not ch_link and ch.get("username"):
                    ch_link = f"https://t.me/{ch['username']}"
                try:
                    member = await bot.get_chat_member(ch_id, activator.telegram_id)
                    if getattr(member, "status", None) in {"left", "kicked"}:
                        if send_link and not ch_link:
                            try:
                                inv = await bot.create_chat_invite_link(ch_id)
                                ch_link = getattr(inv, "invite_link", None)
                            except Exception:
                                ch_link = None
                        missing.append((ch_name, ch_link if send_link else None))
                except Exception as exc:
                    log.warning("sub-check failed for ch=%s: %r", ch_id, exc)
                    missing.append((ch_name, ch_link if send_link else None))
            if missing:
                parts = []
                for name, link in missing:
                    if link:
                        parts.append(f'<a href="{link}">{name}</a>')
                    else:
                        parts.append(name)
                raise ChequeError(t.SVC_CHQ_SUBSCRIBE_PREFIX + ", ".join(parts))

    # Boost-гейт: активатор должен забустить подключённые каналы/группы.
    if getattr(cheque, "boost_channels_json", None):
        import json
        try:
            bchannels = json.loads(cheque.boost_channels_json) or []
        except Exception:
            bchannels = []
        if bchannels and bot is not None:
            missing = []  # list of (name, boost_link|None)
            for ch in bchannels:
                ch_id = ch.get("id"); ch_name = ch.get("name") or str(ch_id)
                if ch_id is None:
                    continue
                blink = ch.get("boost_link")
                try:
                    res = await bot.get_user_chat_boosts(ch_id, activator.telegram_id)
                    boosts = getattr(res, "boosts", None) or []
                    if not boosts:
                        missing.append((ch_name, blink))
                except Exception as exc:
                    log.warning("boost-check failed for ch=%s: %r", ch_id, exc)
                    missing.append((ch_name, blink))
            if missing:
                parts = []
                for name, link in missing:
                    if link:
                        parts.append(f'<a href="{link}">{name}</a>')
                    else:
                        parts.append(name)
                raise ChequeError(t.SVC_CHQ_BOOST_PREFIX + ", ".join(parts))

    # Password-гейт.
    if cheque.password_hash:
        if not password_attempt:
            raise ChequeError("__PASSWORD_REQUIRED__")  # маркер для handler'а
        import hashlib
        attempted = hashlib.sha256(password_attempt.encode("utf-8")).hexdigest()
        if attempted != cheque.password_hash:
            raise ChequeError(t.SVC_CHQ_WRONG_PASSWORD)

    # Критическая денежная секция под keyed_lock по чеку: сериализует
    # параллельные активации И отмену (cancel_cheque берёт тот же ключ),
    # чтобы нельзя было дважды выплатить один слот или выплатить + вернуть
    # его же автору. Гейты перечитываем под локом (свежее состояние из БД).
    async with keyed_lock(f"cheque:{cheque.id}"):
        cheque = (
            await db.execute(select(Cheque).where(Cheque.id == cheque.id))
        ).scalar_one_or_none()
        if cheque is None:
            raise ChequeError(t.SVC_CHQ_NOT_FOUND)
        if cheque.status != ChequeStatus.ACTIVE:
            raise ChequeError(t.SVC_CHQ_INACTIVE)
        if cheque.fund_tx_hash is None:
            raise ChequeError(t.SVC_CHQ_NOT_FUNDED_YET)
        if cheque.remaining_activations <= 0:
            raise ChequeError(t.SVC_CHQ_DEPLETED)

        # Не давать активировать один и тот же чек дважды.
        already = (
            await db.execute(
                select(ChequeActivation.id).where(
                    ChequeActivation.cheque_id == cheque.id,
                    ChequeActivation.activator_user_id == activator.id,
                )
            )
        ).scalar_one_or_none()
        if already is not None:
            raise ChequeError(t.SVC_CHQ_ALREADY_ACTIVATED)

        # Получатель: явно переданный кошелёк (напр. кошелёк топика, где активируют —
        # его создаёт handler, если в топике кошелька не было) имеет приоритет.
        primary = recipient_account
        if primary is None:
            # Иначе — основной кошелёк активатора (is_favorite=True).
            primary = (
                await db.execute(
                    select(Account).where(
                        Account.user_id == activator.id,
                        Account.account_type == AccountType.TON_WALLET,
                        Account.is_active.is_(True),
                        Account.is_favorite.is_(True),
                    ).limit(1)
                )
            ).scalar_one_or_none()
        if primary is None:
            # Fallback: любой первый активный кошелёк.
            primary = (
                await db.execute(
                    select(Account).where(
                        Account.user_id == activator.id,
                        Account.account_type == AccountType.TON_WALLET,
                        Account.is_active.is_(True),
                    ).order_by(Account.id.asc()).limit(1)
                )
            ).scalar_one_or_none()
        if primary is None:
            raise ChequeError(
                t.SVC_CHQ_NO_WALLET
            )

        # Резервируем активацию ДО отправки — чтобы при параллельных кликах
        # счётчик защёлкнулся. При ошибке отправки откатим (rollback_activation).
        cheque.remaining_activations -= 1
        if cheque.remaining_activations == 0:
            cheque.status = ChequeStatus.DEPLETED
        activation = ChequeActivation(
            cheque_id=cheque.id,
            activator_user_id=activator.id,
            recipient_address=primary.external_ref,
        )
        db.add(activation)
        await db.commit()
        await db.refresh(cheque)
        await db.refresh(activation)

    payout_params = {
        "to_address": primary.external_ref,
        "symbol": cheque.currency,
        "amount": cheque.amount_per_activation,
        "jetton_master": cheque.jetton_master,
        "jetton_decimals": cheque.jetton_decimals,
    }
    return cheque, activation, primary.external_ref, payout_params


async def execute_cheque_payout(
    *, to_address: str, symbol: str, amount,
    jetton_master: str | None, jetton_decimals: int | None,
) -> str:
    """On-chain выплата treasury → получатель. Возвращает tx_hash."""
    tx_hash = await execute_transfer(
        seed_phrase=TREASURY_SEED,
        from_address=TREASURY_ADDRESS,
        to_address=to_address,
        symbol=symbol,
        amount=amount,
        memo="cheque-payout",
        fee_amount=Decimal("0"),
        fee_symbol=None,
        jetton_master=jetton_master if symbol != "TON" else None,
        jetton_decimals=jetton_decimals if symbol != "TON" else None,
    )
    return tx_hash or ""


async def rollback_activation(
    db: AsyncSession, *, cheque_id: int, activation_id: int,
) -> None:
    """Возвращает зарезервированный слот (выплата провалилась)."""
    cheque = (
        await db.execute(select(Cheque).where(Cheque.id == cheque_id))
    ).scalar_one_or_none()
    if cheque is not None:
        cheque.remaining_activations += 1
        if cheque.status == ChequeStatus.DEPLETED:
            cheque.status = ChequeStatus.ACTIVE
    act = (
        await db.execute(
            select(ChequeActivation).where(ChequeActivation.id == activation_id)
        )
    ).scalar_one_or_none()
    if act is not None:
        await db.delete(act)
    await db.commit()


async def set_activation_tx(
    db: AsyncSession, *, activation_id: int, tx_hash: str | None,
) -> None:
    act = (
        await db.execute(
            select(ChequeActivation).where(ChequeActivation.id == activation_id)
        )
    ).scalar_one_or_none()
    if act is not None:
        act.payout_tx_hash = tx_hash or None
        await db.commit()


async def activate_cheque(
    db: AsyncSession,
    *,
    slug: str,
    activator: User,
    is_premium: bool = False,
    activator_username: str | None = None,
    password_attempt: str | None = None,
    bot=None,
) -> tuple[Cheque, ChequeActivation, str]:
    """Синхронная активация (резерв + выплата + откат при ошибке). Оставлена
    для обратной совместимости; «быстрый» путь в handler'е делает выплату фоном."""
    cheque, activation, recipient, params = await reserve_activation(
        db, slug=slug, activator=activator, is_premium=is_premium,
        activator_username=activator_username, password_attempt=password_attempt,
        bot=bot,
    )
    try:
        tx_hash = await execute_cheque_payout(**params)
    except SendError as exc:
        await rollback_activation(
            db, cheque_id=cheque.id, activation_id=activation.id,
        )
        raise ChequeError(t.SVC_CHQ_PAYOUT_FAILED.format(exc=exc))
    await set_activation_tx(db, activation_id=activation.id, tx_hash=tx_hash)
    await db.refresh(cheque)
    await db.refresh(activation)
    log.info(
        "cheque activated: slug=%s by=%s payout_tx=%s",
        cheque.slug, activator.id, tx_hash,
    )
    return cheque, activation, recipient


# ---------------------------------------------------------------------------
# Отмена / удаление
# ---------------------------------------------------------------------------

async def cancel_cheque(
    db: AsyncSession,
    *,
    cheque_id: int,
    owner: User,
) -> tuple[Cheque, Decimal, str]:
    """
    Возвращает остаток автору и помечает чек CANCELLED.
    Возвращает (cheque, refund_amount, tx_hash).
    """
    if not is_configured():
        raise ChequeError(t.SVC_CHQ_TREASURY)

    # Под keyed_lock (тот же ключ, что у активации) атомарно ЗАКРЫВАЕМ чек:
    # фиксируем сумму возврата по текущему остатку и помечаем CANCELLED, чтобы
    # параллельная активация больше не могла выплатить слот. Возврат в казну→
    # автору делаем ПОСЛЕ снятия лока (медленная on-chain отправка), а при её
    # провале откатываем чек обратно в ACTIVE (средства не теряются).
    async with keyed_lock(f"cheque:{cheque_id}"):
        cheque = (
            await db.execute(select(Cheque).where(Cheque.id == cheque_id))
        ).scalar_one_or_none()
        if cheque is None:
            raise ChequeError(t.SVC_CHQ_NOT_FOUND)
        if cheque.creator_user_id != owner.id:
            raise ChequeError(t.SVC_CHQ_NOT_YOURS)
        if cheque.status != ChequeStatus.ACTIVE:
            raise ChequeError(t.SVC_CHQ_INACTIVE)
        # Нельзя отменять/удалять, пока резерв (creator → treasury) не дошёл:
        # иначе казна вернёт автору сумму, которую он ещё не внёс (утечка).
        if cheque.fund_tx_hash is None:
            raise ChequeError(t.SVC_CHQ_NOT_FUNDED_YET)

        # Refund — на основной кошелёк автора.
        primary = (
            await db.execute(
                select(Account).where(
                    Account.user_id == owner.id,
                    Account.account_type == AccountType.TON_WALLET,
                    Account.is_active.is_(True),
                    Account.is_favorite.is_(True),
                ).limit(1)
            )
        ).scalar_one_or_none()
        if primary is None:
            primary = (
                await db.execute(
                    select(Account).where(
                        Account.user_id == owner.id,
                        Account.account_type == AccountType.TON_WALLET,
                        Account.is_active.is_(True),
                    ).order_by(Account.id.asc()).limit(1)
                )
            ).scalar_one_or_none()
        if primary is None:
            raise ChequeError(t.SVC_CHQ_NO_WALLET_RETURN)

        orig_remaining = cheque.remaining_activations
        refund_amount = (
            cheque.amount_per_activation * orig_remaining
        ).normalize()
        # Закрываем сразу (внутри лока) — активации больше не пройдут.
        cheque.status = ChequeStatus.CANCELLED
        cheque.remaining_activations = 0
        await db.commit()
        await db.refresh(cheque)

    if refund_amount <= 0:
        return cheque, Decimal("0"), ""

    try:
        tx_hash = await execute_transfer(
            seed_phrase=TREASURY_SEED,
            from_address=TREASURY_ADDRESS,
            to_address=primary.external_ref,
            symbol=cheque.currency,
            amount=refund_amount,
            memo="cheque-refund",
            fee_amount=Decimal("0"),
            fee_symbol=None,
            jetton_master=cheque.jetton_master,
            jetton_decimals=cheque.jetton_decimals,
        )
    except SendError as exc:
        # Возврат не ушёл — откатываем чек в ACTIVE, чтобы средства автора не
        # «сгорели» и он мог повторить отмену.
        async with keyed_lock(f"cheque:{cheque_id}"):
            ch2 = (
                await db.execute(select(Cheque).where(Cheque.id == cheque_id))
            ).scalar_one_or_none()
            if ch2 is not None and ch2.status == ChequeStatus.CANCELLED:
                ch2.status = ChequeStatus.ACTIVE
                ch2.remaining_activations = orig_remaining
                await db.commit()
        raise ChequeError(t.SVC_CHQ_RETURN_FAILED.format(exc=exc))

    log.info(
        "cheque cancelled: id=%s refund=%s %s tx=%s",
        cheque.id, refund_amount, cheque.currency, tx_hash,
    )
    return cheque, refund_amount, tx_hash or ""


# ---------------------------------------------------------------------------
# Чтение
# ---------------------------------------------------------------------------

async def get_cheque_by_slug(db: AsyncSession, slug: str) -> Cheque | None:
    return (
        await db.execute(select(Cheque).where(Cheque.slug == slug))
    ).scalar_one_or_none()


async def get_cheque_by_id(db: AsyncSession, cheque_id: int) -> Cheque | None:
    return (
        await db.execute(select(Cheque).where(Cheque.id == cheque_id))
    ).scalar_one_or_none()


async def list_active_cheques(
    db: AsyncSession, user_id: int,
) -> list[Cheque]:
    rows = (
        await db.execute(
            select(Cheque).where(
                Cheque.creator_user_id == user_id,
                Cheque.status == ChequeStatus.ACTIVE,
            ).order_by(Cheque.created_at.desc())
        )
    ).scalars().all()
    return list(rows)


# ---------------------------------------------------------------------------
# Реконсиляция оптимистичного режима (подвисшие выплаты/фондирования)
# ---------------------------------------------------------------------------

# Через сколько секунд после клика начинаем ретраить незавершённую выплату.
RECONCILE_RETRY_AFTER_SEC = 120
# Через сколько секунд окончательно сдаёмся и откатываем слот.
RECONCILE_GIVEUP_AFTER_SEC = 1800


async def reconcile_pending(bot=None) -> None:
    """Чинит чеки, зависшие из-за фонового перевода (рестарт/сбой relay):

    • активации без `payout_tx_hash` → ретраим выплату (treasury→получатель),
      адрес/сумма известны; после GIVEUP — откат слота + уведомление;
    • чеки без `fund_tx_hash` (фондирование не дошло — seed источника мы не
      храним, ретрай невозможен) → отменяем (CANCELLED) + уведомление.
    """
    if not is_configured():
        return
    from datetime import datetime, timedelta
    from app.db.session import SessionLocal

    now = datetime.utcnow()
    retry_cutoff = now - timedelta(seconds=RECONCILE_RETRY_AFTER_SEC)
    giveup_cutoff = now - timedelta(seconds=RECONCILE_GIVEUP_AFTER_SEC)

    # 1) Подвисшие выплаты.
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(ChequeActivation, Cheque)
                .join(Cheque, Cheque.id == ChequeActivation.cheque_id)
                .where(
                    ChequeActivation.payout_tx_hash.is_(None),
                    ChequeActivation.activated_at < retry_cutoff,
                )
                .limit(50)
            )
        ).all()
    for act, cheque in rows:
        if act.activated_at < giveup_cutoff:
            async with SessionLocal() as db2:
                await rollback_activation(
                    db2, cheque_id=cheque.id, activation_id=act.id,
                )
            log.warning("reconcile: gave up payout, rolled back activation id=%s", act.id)
            if bot is not None:
                try:
                    async with SessionLocal() as db3:
                        u = (await db3.execute(
                            select(User).where(User.id == act.activator_user_id)
                        )).scalar_one_or_none()
                    if u:
                        await bot.send_message(
                            u.telegram_id,
                            t.SVC_CHQ_PAYOUT_SLOT_RETURNED,
                        )
                except Exception:
                    pass
            continue
        try:
            tx = await execute_cheque_payout(
                to_address=act.recipient_address,
                symbol=cheque.currency,
                amount=cheque.amount_per_activation,
                jetton_master=cheque.jetton_master,
                jetton_decimals=cheque.jetton_decimals,
            )
            async with SessionLocal() as db2:
                await set_activation_tx(db2, activation_id=act.id, tx_hash=tx)
            log.info("reconcile: retried payout ok for activation id=%s tx=%s", act.id, tx)
        except Exception as exc:
            log.warning("reconcile: payout retry failed for activation id=%s: %r", act.id, exc)

    # 2) Неотфондированные чеки → отмена.
    async with SessionLocal() as db:
        unfunded = (
            await db.execute(
                select(Cheque).where(
                    Cheque.fund_tx_hash.is_(None),
                    Cheque.status == ChequeStatus.ACTIVE,
                    Cheque.created_at < retry_cutoff,
                ).limit(50)
            )
        ).scalars().all()
    for ch in unfunded:
        async with SessionLocal() as db2:
            await cancel_unfunded_cheque(db2, cheque_id=ch.id)
        log.warning("reconcile: cancelled unfunded cheque id=%s slug=%s", ch.id, ch.slug)
        if bot is not None:
            try:
                async with SessionLocal() as db3:
                    u = (await db3.execute(
                        select(User).where(User.id == ch.creator_user_id)
                    )).scalar_one_or_none()
                if u:
                    ek = dict(
                        chat_id=u.telegram_id,
                        text=t.SVC_CHQ_CREATE_FAILED,
                    )
                    if ch.creator_topic_id:
                        ek["message_thread_id"] = ch.creator_topic_id
                    await bot.send_message(**ek)
            except Exception:
                pass
