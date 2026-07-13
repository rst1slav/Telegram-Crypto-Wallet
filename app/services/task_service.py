"""
Задания («Задания» в главном меню) — простые кампании, за выполнение которых
юзер получает крипто-награду на основной кошелёк.

Задания добавляются ВРУЧНУЮ здесь, в списке `TASKS`. Раздел в меню открывается
только когда есть хотя бы одно активное задание. Проверка выполнения смотрит
только на действия ПОСЛЕ `starts_at` задания — всё, что было раньше момента
добавления задания, не засчитывается.

Награды выдаются с того же payout-кошелька, что и реферальные выплаты
(REFERRAL_PAYOUT_SEED / UQAcXb2rzOIsOgrfL7mGO6oYlOwYnjSQKn5jZto8t3wly4DU), на
основной (is_favorite) кошелёк юзера. Двойную выдачу закрывает
UNIQUE(task_slug, user_id) + keyed_lock в хендлере.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Account, AccountType, Currency, TaskCompletion, Transaction, TransactionType,
    User,
)

log = logging.getLogger(__name__)

# Payout-кошелёк наград (тот же, что и реферальные выплаты).
_PAYOUT_SEED = os.getenv("REFERRAL_PAYOUT_SEED", "").strip()
PAYOUT_ADDRESS = "UQAcXb2rzOIsOgrfL7mGO6oYlOwYnjSQKn5jZto8t3wly4DU"


# ---------------------------------------------------------------------------
# Определение заданий (добавляются вручную)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Task:
    slug: str
    title: str            # короткое имя (кнопка + заголовок)
    description: str      # текст задачи («Задача: …»)
    reward_amount: Decimal
    reward_symbol: str    # "USDT"
    limit: int            # глобальный лимит выполнений (по всем юзерам)
    starts_at: datetime   # с какого момента засчитываются действия (UTC)
    kind: str             # "deposit" — тип проверки
    min_usd: Decimal = Decimal("0")  # порог для kind="deposit"
    active: bool = True


# Тестовое первое задание: пополнить любой кошелёк на $1, награда 0.5 USDT,
# лимит 3 выполнения. Действия до starts_at не засчитываются.
TASKS: list[Task] = [
    Task(
        slug="first_deposit",
        title="Первое задание",
        description="Пополните любой кошелёк на сумму 1$.",
        reward_amount=Decimal("0.5"),
        reward_symbol="USDT",
        limit=3,
        starts_at=datetime(2026, 7, 1, 0, 0, 0),
        kind="deposit",
        min_usd=Decimal("1"),
    ),
]


def get_task(slug: str) -> Task | None:
    for tk in TASKS:
        if tk.slug == slug:
            return tk
    return None


def active_tasks() -> list[Task]:
    return [tk for tk in TASKS if tk.active]


def is_payout_configured() -> bool:
    return bool(_PAYOUT_SEED)


# ---------------------------------------------------------------------------
# Состояние выполнения
# ---------------------------------------------------------------------------

async def completions_count(db: AsyncSession, slug: str) -> int:
    """Сколько раз задание уже выполнено (всеми юзерами)."""
    return (await db.execute(
        select(func.count(TaskCompletion.id)).where(TaskCompletion.task_slug == slug)
    )).scalar() or 0


async def user_completed(db: AsyncSession, slug: str, user_id: int) -> bool:
    return (await db.execute(
        select(TaskCompletion.id).where(
            and_(TaskCompletion.task_slug == slug, TaskCompletion.user_id == user_id)
        ).limit(1)
    )).first() is not None


# ---------------------------------------------------------------------------
# Проверка условия
# ---------------------------------------------------------------------------

def _convert_to_usd(amount: Decimal, currency, uah_per_usd: Decimal, ton_usd: Decimal) -> Decimal:
    if currency == Currency.USD:
        return amount
    if currency == Currency.UAH:
        return amount / uah_per_usd if uah_per_usd > 0 else Decimal("0")
    if currency == Currency.TON:
        return amount * ton_usd
    return amount


async def check_condition(db: AsyncSession, task: Task, user_id: int) -> bool:
    """True если юзер выполнил условие задания (учитываются действия только
    после task.starts_at)."""
    if task.kind == "deposit":
        from app.services.fx_service import FxService
        from app.services.ton_service import TonService
        rows = list((await db.execute(
            select(Transaction).where(
                and_(
                    Transaction.user_id == user_id,
                    Transaction.tx_type == TransactionType.INCOME,
                    Transaction.created_at >= task.starts_at,
                )
            )
        )).scalars().all())
        if not rows:
            return False
        uah_per_usd = await FxService().latest_uah_per_usd(db) or Decimal("40")
        ton_usd = await TonService().ton_price_usd() or Decimal("3")
        for tx in rows:
            usd = _convert_to_usd(Decimal(tx.amount or 0), tx.currency, uah_per_usd, ton_usd)
            if usd >= task.min_usd:
                return True
        return False
    return False


# ---------------------------------------------------------------------------
# Выдача награды
# ---------------------------------------------------------------------------

async def claim(db: AsyncSession, task: Task, user: User) -> tuple[bool, str]:
    """
    Проверяет условие и, если выполнено и лимит не исчерпан, выдаёт награду на
    основной кошелёк юзера. Возвращает (success, message).

    ВАЖНО: вызывать под keyed_lock(f"task:{slug}:{uid}") — иначе двойной тап
    может выдать награду дважды (проверка-затем-действие).
    """
    if not is_payout_configured():
        return False, "⚠️ Выдача наград временно недоступна."

    # Уже получал?
    if await user_completed(db, task.slug, user.id):
        return False, "✅ Вы уже выполнили это задание."

    # Глобальный лимит исчерпан?
    if await completions_count(db, task.slug) >= task.limit:
        return False, "🚫 Лимит выполнений исчерпан."

    # Условие выполнено?
    if not await check_condition(db, task, user.id):
        return False, "❌ Условие ещё не выполнено. Выполните задание и попробуйте снова."

    # Основной кошелёк.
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
        return False, "⚠️ Нет основного кошелька для получения награды."

    from app.services.send_service import (
        JETTON_MASTERS, SendError, execute_transfer,
    )
    meta = JETTON_MASTERS.get(task.reward_symbol.upper())
    if not meta:
        return False, f"⚠️ Награда в {task.reward_symbol} не поддерживается."
    master, decimals = meta
    amount = Decimal(task.reward_amount).quantize(Decimal("0.000001"))

    try:
        tx_hash = await execute_transfer(
            seed_phrase=_PAYOUT_SEED,
            from_address=PAYOUT_ADDRESS,
            to_address=primary.external_ref,
            symbol=task.reward_symbol.upper(),
            amount=amount,
            memo=f"task {task.slug}",
            fee_amount=Decimal("0"),
            fee_symbol=None,
            jetton_master=master,
            jetton_decimals=decimals,
        )
    except SendError as exc:
        log.warning("task claim failed for uid=%s task=%s: %s", user.telegram_id, task.slug, exc)
        return False, f"⚠️ Не удалось выдать награду: {exc}"
    except Exception as exc:
        log.exception("task claim exception uid=%s task=%s", user.telegram_id, task.slug)
        return False, f"⚠️ Не удалось выдать награду: {exc}"

    db.add(TaskCompletion(
        task_slug=task.slug,
        user_id=user.id,
        reward_amount=amount,
        reward_symbol=task.reward_symbol.upper(),
        tx_hash=str(tx_hash or "") or None,
    ))
    await db.commit()

    # Учёт расхода (маркетинг — та же категория, что и реф-выплаты не мешаем).
    try:
        from app.services import fee_ledger_service
        await fee_ledger_service.expense("task", amount, note=task.slug)
    except Exception:
        pass

    log.info("task: paid %s %s to uid=%s for task=%s",
             amount, task.reward_symbol, user.telegram_id, task.slug)
    return True, f"🎉 Награда {amount} {task.reward_symbol.upper()} отправлена на основной кошелёк!"
