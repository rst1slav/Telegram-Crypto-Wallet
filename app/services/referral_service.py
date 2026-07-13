"""
Реферальная система.

• Каждому юзеру при первом контакте генерится `referral_code` (8 символов).
• Deeplink `/start ref<code>` или `/start ref<code>p2p` помечает новый
  юзер в `referred_by_user_id`.
• При отправке средств (когда юзер тратит fee на FEE_WALLET) 30% от fee
  начисляется в USD на referral_pending_usd рефовода.
• Вывод (≥ $1) шлёт эквивалент TON из FEE_WALLET на primary-кошелёк юзера.
• Активный реферал — тот у кого есть Transaction.created_at < 30 дней.

Логика собрана в этот сервис чтобы handlers оставались тонкими.
"""
from __future__ import annotations

import logging
import os
import secrets
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Account, AccountType, ReferralReward, Transaction, User,
)
from app.localization import t

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Доля fee которая уходит рефоводу.
SEND_FEE_REFERRAL_SHARE = Decimal("0.30")
P2P_FEE_REFERRAL_SHARE = Decimal("0.20")
INVOICE_FEE_REFERRAL_SHARE = Decimal("0.15")
SWAP_FEE_REFERRAL_SHARE = Decimal("0.15")

# Минимальная сумма для вывода (USD).
MIN_WITHDRAW_USD = Decimal("1")

# Окно активности «активного» реферала (дни).
ACTIVE_WINDOW_DAYS = 30

# Выделенный payout-кошелёк для реферальных наград (отдельно от FEE_WALLET
# куда копятся комиссии). Юзер пополняет его USDT'ом вручную, бот шлёт оттуда.
_REFERRAL_PAYOUT_SEED = os.getenv("REFERRAL_PAYOUT_SEED", "").strip()
REFERRAL_PAYOUT_ADDRESS = "UQAcXb2rzOIsOgrfL7mGO6oYlOwYnjSQKn5jZto8t3wly4DU"


def is_payout_configured() -> bool:
    return bool(_REFERRAL_PAYOUT_SEED)


# ---------------------------------------------------------------------------
# Code generation & deeplink parsing
# ---------------------------------------------------------------------------

def _gen_code() -> str:
    """8 символов из base64 без `-` и `_`."""
    raw = secrets.token_urlsafe(8)
    return raw.replace("-", "x").replace("_", "y").lower()[:8]


async def ensure_referral_code(db: AsyncSession, user: User) -> str:
    """Возвращает referral_code юзера, создавая если ещё не было."""
    if user.referral_code:
        return user.referral_code
    for _ in range(5):
        code = _gen_code()
        exists = (await db.execute(
            select(User.id).where(User.referral_code == code)
        )).first()
        if not exists:
            user.referral_code = code
            await db.commit()
            await db.refresh(user)
            return code
    # Невероятный коллизион → берём id-based fallback.
    user.referral_code = f"u{user.id}"
    await db.commit()
    await db.refresh(user)
    return user.referral_code


# Известные суффиксы-назначения ссылок-приглашений: после привязки реферала
# юзера отправляют в соответствующий раздел в топике основного кошелька.
_REF_DESTINATIONS = ("exchange", "p2p")


def parse_referral_payload(payload: str) -> tuple[str, str] | None:
    """
    `/start ref<code>` → (code, dest="")
    `/start ref<code>exchange` → (code, dest="exchange")
    `/start ref<code>p2p` → (code, dest="p2p")
    Возвращает (code, dest) или None если payload не реферальный.

    Назначение (exchange/p2p) — это суффикс ссылки-приглашения; его нужно
    отрезать, чтобы восстановить чистый реферальный код, и вернуть отдельно,
    чтобы стартовый хендлер открыл нужный раздел. Раньше отрезался только `p2p`,
    поэтому ссылка «Обмен» (`ref<code>exchange`) молча не привязывала реферала —
    код не находился.
    """
    s = (payload or "").strip()
    if not s.startswith("ref"):
        return None
    rest = s[3:]
    dest = ""
    for suffix in _REF_DESTINATIONS:
        if rest.endswith(suffix):
            dest = suffix
            rest = rest[: -len(suffix)]
            break
    code = rest.strip()
    if len(code) < 4 or len(code) > 16:
        return None
    return code, dest


async def accept_referral(
    db: AsyncSession, new_user: User, code: str,
) -> bool:
    """
    Привязывает new_user к рефоводу с кодом `code`. True если успешно.
    Игнорирует если:
      • new_user уже имеет referred_by
      • code совпадает с кодом самого new_user (self-referral)
      • рефовод с таким code не найден
    """
    if new_user.referred_by_user_id:
        return False
    if new_user.referral_code and new_user.referral_code == code:
        return False
    referrer = (await db.execute(
        select(User).where(User.referral_code == code)
    )).scalar_one_or_none()
    if referrer is None or referrer.id == new_user.id:
        return False
    new_user.referred_by_user_id = referrer.id
    await db.commit()
    log.info(
        "referral: user uid=%s linked to referrer uid=%s (code=%s)",
        new_user.telegram_id, referrer.telegram_id, code,
    )
    return True


# ---------------------------------------------------------------------------
# Reward accrual
# ---------------------------------------------------------------------------

async def notify_referrer_reward(db, bot, referrer, reward_usd, *, source: str = "") -> None:
    """Пуш реферату о новой награде — с учётом настройки уведомлений
    `ref_rewards` (off → молчим, silent → без звука, on → со звуком).
    Сумма показывается в базовой валюте реферовода."""
    if bot is None or referrer is None or reward_usd is None or reward_usd <= 0:
        return
    try:
        from app.services import notification_service as _notif
        send_ok, silent = await _notif.resolve(db, referrer.id, "ref_rewards")
        if not send_ok:
            return
        base_ccy = (
            referrer.base_currency.value
            if getattr(referrer, "base_currency", None) else "USD"
        )
        from app.bot.handlers.profile import fmt_usd_in_base
        amt = await fmt_usd_in_base(Decimal(reward_usd), base_ccy)
        await bot.send_message(
            referrer.telegram_id,
            t.lang(getattr(referrer, "language", "ru")).REF_REWARD_NOTIFY.format(amt=amt),
            parse_mode="HTML",
            disable_notification=silent,
        )
    except Exception:
        log.warning("referral reward notify failed (non-fatal)", exc_info=False)


async def accrue_send_fee(
    db: AsyncSession,
    referee: User,
    *,
    fee_amount: Decimal,
    fee_currency: str,
    ton_price_usd: Decimal | None = None,
    bot=None,
) -> ReferralReward | None:
    """
    Зачисляет 30% от fee на pending-баланс рефовода. Возвращает созданную
    ReferralReward запись или None если рефовода нет / fee=0 / валюта не
    конвертируется в USD.
    """
    if referee.referred_by_user_id is None or fee_amount <= 0:
        return None

    # Считаем USD-эквивалент fee.
    usd = _to_usd(fee_amount, fee_currency, ton_price_usd)
    if usd is None or usd <= 0:
        return None

    share = (usd * SEND_FEE_REFERRAL_SHARE).quantize(Decimal("0.000001"))
    referrer = (await db.execute(
        select(User).where(User.id == referee.referred_by_user_id)
    )).scalar_one_or_none()
    if referrer is None:
        return None
    reward = ReferralReward(
        referrer_user_id=referrer.id,
        referee_user_id=referee.id,
        source="send_fee",
        amount_usd=share,
        fee_currency=fee_currency.upper(),
        fee_amount=fee_amount,
    )
    db.add(reward)
    referrer.referral_pending_usd = (
        Decimal(referrer.referral_pending_usd or 0) + share
    ).quantize(Decimal("0.0001"))
    await db.commit()
    log.info(
        "referral: +%.4f USD to uid=%s (from referee uid=%s send_fee %s %s)",
        float(share), referrer.telegram_id, referee.telegram_id,
        fee_amount, fee_currency,
    )
    await notify_referrer_reward(db, bot, referrer, share, source="send_fee")
    return reward


async def accrue_fee_usd(
    db: AsyncSession,
    referee: User,
    *,
    fee_usd: Decimal,
    share: Decimal,
    source: str,
    fee_currency: str = "USD",
    fee_amount: Decimal | None = None,
    bot=None,
) -> ReferralReward | None:
    """
    Универсальное начисление: зачисляет `share` от уже посчитанного в USD fee
    на pending-баланс рефовода. Для обменов/счетов/подписок, где комиссия
    известна сразу в USD-эквиваленте. Возвращает ReferralReward или None.
    """
    if referee.referred_by_user_id is None or fee_usd is None or fee_usd <= 0:
        return None
    if share <= 0:
        return None
    reward_usd = (fee_usd * share).quantize(Decimal("0.000001"))
    if reward_usd <= 0:
        return None
    referrer = (await db.execute(
        select(User).where(User.id == referee.referred_by_user_id)
    )).scalar_one_or_none()
    if referrer is None:
        return None
    reward = ReferralReward(
        referrer_user_id=referrer.id,
        referee_user_id=referee.id,
        source=source,
        amount_usd=reward_usd,
        fee_currency=(fee_currency or "USD").upper(),
        fee_amount=(fee_amount if fee_amount is not None else fee_usd),
    )
    db.add(reward)
    referrer.referral_pending_usd = (
        Decimal(referrer.referral_pending_usd or 0) + reward_usd
    ).quantize(Decimal("0.0001"))
    await db.commit()
    log.info(
        "referral: +%.6f USD to uid=%s (from referee uid=%s %s)",
        float(reward_usd), referrer.telegram_id, referee.telegram_id, source,
    )
    await notify_referrer_reward(db, bot, referrer, reward_usd, source=source)
    return reward


def _to_usd(
    amount: Decimal, currency: str, ton_price_usd: Decimal | None,
) -> Decimal | None:
    sym = (currency or "").upper().replace("₮", "T")
    if sym in {"USD", "USDT", "USDC", "DAI", "BUSD", "TUSD"}:
        return Decimal(amount)
    if sym == "TON" and ton_price_usd:
        return Decimal(amount) * Decimal(ton_price_usd)
    return None


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

async def get_stats(db: AsyncSession, user: User) -> dict:
    """Сводка для UI: invited, active, pending USD, paid USD."""
    invited = (await db.execute(
        select(func.count(User.id)).where(User.referred_by_user_id == user.id)
    )).scalar() or 0

    cutoff = datetime.utcnow() - timedelta(days=ACTIVE_WINDOW_DAYS)
    active = (await db.execute(
        select(func.count(func.distinct(User.id)))
        .select_from(User)
        .join(Transaction, Transaction.user_id == User.id)
        .where(User.referred_by_user_id == user.id)
        .where(Transaction.created_at >= cutoff)
    )).scalar() or 0

    return {
        "invited": invited,
        "active": active,
        "pending_usd": Decimal(user.referral_pending_usd or 0),
        "paid_usd": Decimal(user.referral_paid_usd or 0),
        "notify": bool(user.referral_notify),
    }


# ---------------------------------------------------------------------------
# Withdrawal
# ---------------------------------------------------------------------------

async def withdraw(
    db: AsyncSession, user: User, bot,
) -> tuple[bool, str]:
    """
    Выплачивает pending-баланс юзеру на его primary-кошелёк TON-ом.
    Возвращает (success, message).
    """
    tu = t.lang(getattr(user, "language", "ru"))
    if not is_payout_configured():
        return False, tu.REF_PAYOUT_UNAVAILABLE

    pending = Decimal(user.referral_pending_usd or 0)
    if pending < MIN_WITHDRAW_USD:
        return False, tu.REF_PAYOUT_MIN.format(min=MIN_WITHDRAW_USD)

    # Primary wallet юзера.
    primary = (await db.execute(
        select(Account).where(
            and_(
                Account.user_id == user.id,
                Account.account_type == AccountType.TON_WALLET,
                Account.is_active.is_(True),
                Account.is_favorite.is_(True),
            )
        ).limit(1)
    )).scalar_one_or_none()
    if primary is None:
        return False, tu.REF_PAYOUT_NO_PRIMARY

    # Выплата в USDT (стейбл 1:1 USD). Источник — отдельный
    # REFERRAL_PAYOUT_ADDRESS (не FEE_WALLET).
    from app.services.send_service import (
        JETTON_MASTERS, SendError, execute_transfer,
    )
    usdt_meta = JETTON_MASTERS.get("USDT")
    if not usdt_meta:
        return False, tu.REF_PAYOUT_NO_USDT
    usdt_master, usdt_decimals = usdt_meta
    usdt_amount = pending.quantize(Decimal("0.000001"))
    if usdt_amount <= 0:
        return False, tu.REF_PAYOUT_TOO_SMALL

    try:
        await execute_transfer(
            seed_phrase=_REFERRAL_PAYOUT_SEED,
            from_address=REFERRAL_PAYOUT_ADDRESS,
            to_address=primary.external_ref,
            symbol="USDT",
            amount=usdt_amount,
            memo="referral payout",
            fee_amount=Decimal("0"),
            fee_symbol=None,
            jetton_master=usdt_master,
            jetton_decimals=usdt_decimals,
        )
    except SendError as exc:
        log.warning("referral withdraw failed for uid=%s: %s", user.telegram_id, exc)
        return False, tu.REF_PAYOUT_ERROR.format(exc=exc)
    except Exception as exc:
        log.exception("referral withdraw exception for uid=%s", user.telegram_id)
        return False, tu.REF_PAYOUT_ERROR.format(exc=exc)

    # Учёт расхода: реф-выплата (USDT 1:1 USD).
    try:
        from app.services import fee_ledger_service
        await fee_ledger_service.expense("referral", usdt_amount, note="payout")
    except Exception:
        pass

    # Помечаем все pending-награды как выплаченные + двигаем счётчики.
    await db.execute(
        ReferralReward.__table__.update()
        .where(
            and_(
                ReferralReward.referrer_user_id == user.id,
                ReferralReward.paid_out.is_(False),
            )
        )
        .values(paid_out=True)
    )
    user.referral_paid_usd = (
        Decimal(user.referral_paid_usd or 0) + pending
    ).quantize(Decimal("0.0001"))
    user.referral_pending_usd = Decimal("0")
    await db.commit()
    log.info(
        "referral: paid %.4f USDT to uid=%s",
        float(pending), user.telegram_id,
    )
    return True, tu.REF_PAYOUT_DONE.format(amount=usdt_amount)


async def toggle_notify(db: AsyncSession, user: User) -> bool:
    """Переключает push о наградах. Возвращает новое значение."""
    user.referral_notify = not bool(user.referral_notify)
    await db.commit()
    return user.referral_notify
