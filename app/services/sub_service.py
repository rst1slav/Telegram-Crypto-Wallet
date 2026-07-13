"""
Сервис подписок (subscriptions). Phase 2: подключение каналов/групп,
выборки. Тарифы/оформление/оплата — следующие фазы.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Account, AccountType, SubChannel, SubSpecialOffer, SubTariff, Subscription,
)
from app.i18n import display_ticker
from app.localization import t as L  # алиас: в этом модуле `t` = переменная-тариф

# Комиссия с оплаты подписки: 3% со всех платежей.
SUB_FEE_PCT = Decimal("0.03")
SUB_FEE_THRESHOLD_USD = Decimal("0")  # порог снят (комиссия со всех сумм)


# Частоты списания (дни). Лейблы локализованы в i18n (sub_period_long/short/freq_<days>).
PERIODS_DAYS: list[int] = [7, 30, 60, 90, 180, 270, 360, 720]
# Совместимость: PERIODS[*][0] = дни (handler берёт дни первым элементом).
PERIODS: list[tuple[int, ...]] = [(d,) for d in PERIODS_DAYS]


def _period_label(days: int, kind: str) -> str:
    key = f"sub_period_{kind}_{days}"
    val = L(key)
    if val != key:
        return val
    fb = {
        "long": L.SUB_PERIOD_LONG_FALLBACK,
        "short": L.SUB_PERIOD_SHORT_FALLBACK,
        "freq": L.SUB_PERIOD_FREQ_FALLBACK,
    }[kind]
    return fb.format(days=days)


def period_long(days: int) -> str:
    return _period_label(days, "long")


def period_short(days: int) -> str:
    return _period_label(days, "short")


def period_freq(days: int) -> str:
    return _period_label(days, "freq")


def tariff_currencies_label(tariff: SubTariff) -> str:
    """«Любые» / «GRAM» / «GRAM, USDT» по accepted_currencies_json."""
    if tariff.accept_any or not tariff.accepted_currencies_json:
        return L.SUB_ANY
    try:
        items = json.loads(tariff.accepted_currencies_json)
        syms = [display_ticker(str(i.get("symbol", "")).upper()) for i in items]
        syms = [s for s in syms if s]
    except Exception:
        syms = []
    return ", ".join(syms) if syms else L.SUB_ANY


def tariff_display_name(tariff: SubTariff, all_tariffs: list[SubTariff]) -> str:
    """Кастомное имя, иначе авто-порядковое (Первый/Второй/…) по позиции среди
    авто-именованных тарифов канала (сортировка по sort_order)."""
    if tariff.name:
        return tariff.name
    autos = [x for x in sorted(all_tariffs, key=lambda x: (x.sort_order, x.id))
             if not x.name]
    try:
        idx = next(i for i, x in enumerate(autos) if x.id == tariff.id)
    except StopIteration:
        idx = 0
    key = f"sub_ordinal_{idx + 1}"
    val = L(key)
    return val if val != key else L.SUB_TARIFF_N.format(n=idx + 1)


async def list_tariffs(db: AsyncSession, channel_id: int) -> list[SubTariff]:
    return list(
        (
            await db.execute(
                select(SubTariff)
                .where(SubTariff.channel_id == channel_id)
                .order_by(SubTariff.sort_order.asc(), SubTariff.id.asc())
            )
        ).scalars().all()
    )


async def get_tariff(db: AsyncSession, tariff_id: int) -> SubTariff | None:
    return (
        await db.execute(select(SubTariff).where(SubTariff.id == tariff_id))
    ).scalars().first()


async def create_tariff(
    db: AsyncSession,
    *,
    channel_id: int,
    period_days: int,
    price_usd: Decimal,
    currencies: list[str],
    accept_any: bool,
    referral_pct: int = 0,
) -> SubTariff:
    existing = await list_tariffs(db, channel_id)
    sort_order = (max((t.sort_order for t in existing), default=0)) + 1
    cur_json = (
        None if accept_any
        else json.dumps([{"symbol": s.upper()} for s in currencies], ensure_ascii=False)
    )
    tariff = SubTariff(
        channel_id=channel_id, period_days=period_days, price_usd=price_usd,
        accepted_currencies_json=cur_json, accept_any=accept_any,
        referral_pct=referral_pct, status="active", sort_order=sort_order,
    )
    db.add(tariff)
    await db.commit()
    await db.refresh(tariff)
    return tariff


async def set_tariff_status(db: AsyncSession, tariff_id: int, status: str) -> None:
    t = await get_tariff(db, tariff_id)
    if t is not None:
        t.status = status
        await db.commit()


async def set_tariff_name(db: AsyncSession, tariff_id: int, name: str | None) -> None:
    t = await get_tariff(db, tariff_id)
    if t is not None:
        t.name = name
        await db.commit()


async def set_tariff_referral(db: AsyncSession, tariff_id: int, pct: int) -> None:
    t = await get_tariff(db, tariff_id)
    if t is not None:
        t.referral_pct = pct
        await db.commit()


async def delete_tariff(db: AsyncSession, tariff_id: int) -> None:
    t = await get_tariff(db, tariff_id)
    if t is not None:
        await db.delete(t)
        await db.commit()


def tariff_accepted_symbols(tariff: SubTariff) -> list[str] | None:
    """Список принимаемых символов (внутренние, напр. TON). None = любые."""
    if tariff.accept_any or not tariff.accepted_currencies_json:
        return None
    try:
        items = json.loads(tariff.accepted_currencies_json)
        return [str(i.get("symbol", "")).upper() for i in items if i.get("symbol")]
    except Exception:
        return None


async def primary_wallet(db: AsyncSession, user_id: int, topic_id: int | None = None) -> Account | None:
    """Основной TON-кошелёк юзера: по теме (если задана) → is_favorite → первый."""
    base = select(Account).where(
        Account.user_id == user_id,
        Account.account_type == AccountType.TON_WALLET,
        Account.is_active.is_(True),
    )
    if topic_id is not None:
        acc = (await db.execute(base.where(Account.topic_id == topic_id).limit(1))).scalars().first()
        if acc is not None:
            return acc
    acc = (await db.execute(base.where(Account.is_favorite.is_(True)).limit(1))).scalars().first()
    if acc is not None:
        return acc
    return (await db.execute(base.order_by(Account.id.asc()).limit(1))).scalars().first()


async def create_subscription(
    db: AsyncSession,
    *,
    subscriber_user_id: int,
    channel_id: int,
    tariff_id: int,
    price_usd: Decimal,
    currency: str,
    amount: Decimal,
    period_days: int,
) -> Subscription:
    now = datetime.utcnow()
    expires = now + timedelta(days=period_days)
    sub = Subscription(
        subscriber_user_id=subscriber_user_id, channel_id=channel_id,
        tariff_id=tariff_id, status="active", auto_renew=True,
        price_usd=price_usd, currency=currency, amount=amount,
        started_at=now, expires_at=expires, next_payment_at=expires,
    )
    db.add(sub)
    await db.commit()
    await db.refresh(sub)
    return sub


async def get_subscription(db: AsyncSession, sub_id: int) -> Subscription | None:
    return (
        await db.execute(select(Subscription).where(Subscription.id == sub_id))
    ).scalars().first()


async def active_subscription_for(
    db: AsyncSession, subscriber_user_id: int, channel_id: int,
) -> Subscription | None:
    return (
        await db.execute(
            select(Subscription).where(
                Subscription.subscriber_user_id == subscriber_user_id,
                Subscription.channel_id == channel_id,
                Subscription.status == "active",
            ).order_by(Subscription.id.desc()).limit(1)
        )
    ).scalars().first()


async def set_subscription_status(db: AsyncSession, sub_id: int, status: str) -> None:
    s = await get_subscription(db, sub_id)
    if s is not None:
        s.status = status
        await db.commit()


async def set_auto_renew(db: AsyncSession, sub_id: int, value: bool) -> None:
    s = await get_subscription(db, sub_id)
    if s is not None:
        s.auto_renew = value
        await db.commit()


# ---------------------------------------------------------------------------
# Спецпредложения (Phase 5)
# ---------------------------------------------------------------------------

async def get_offer_for_tariff(db: AsyncSession, tariff_id: int) -> SubSpecialOffer | None:
    return (
        await db.execute(
            select(SubSpecialOffer).where(SubSpecialOffer.tariff_id == tariff_id)
            .order_by(SubSpecialOffer.id.desc()).limit(1)
        )
    ).scalars().first()


async def get_or_create_offer(db: AsyncSession, tariff_id: int) -> SubSpecialOffer:
    offer = await get_offer_for_tariff(db, tariff_id)
    if offer is None:
        offer = SubSpecialOffer(tariff_id=tariff_id, discount_pct=10, is_active=False)
        db.add(offer)
        await db.commit()
        await db.refresh(offer)
    return offer


async def update_offer(db: AsyncSession, offer_id: int, **fields) -> None:
    offer = (
        await db.execute(select(SubSpecialOffer).where(SubSpecialOffer.id == offer_id))
    ).scalars().first()
    if offer is None:
        return
    for k, v in fields.items():
        setattr(offer, k, v)
    await db.commit()


def offer_is_live(offer: SubSpecialOffer | None) -> bool:
    if offer is None or not offer.is_active:
        return False
    if offer.expires_at is not None and offer.expires_at < datetime.utcnow():
        return False
    if offer.max_subscribers is not None and offer.used_count >= offer.max_subscribers:
        return False
    return True


async def has_prior_subscription(db: AsyncSession, user_id: int, channel_id: int) -> bool:
    n = (
        await db.execute(
            select(func.count(Subscription.id)).where(
                Subscription.subscriber_user_id == user_id,
                Subscription.channel_id == channel_id,
            )
        )
    ).scalar() or 0
    return int(n) > 0


async def effective_price(
    db: AsyncSession, tariff: SubTariff, subscriber_user_id: int,
) -> tuple[Decimal, SubSpecialOffer | None]:
    """Цена с учётом живого спецпредложения и его new/old-таргетинга.
    Возвращает (price_usd, применённый offer или None)."""
    base = Decimal(str(tariff.price_usd or 0))
    offer = await get_offer_for_tariff(db, tariff.id)
    if not offer_is_live(offer):
        return base, None
    had = await has_prior_subscription(db, subscriber_user_id, tariff.channel_id)
    if offer.new_only and had:
        return base, None
    if offer.old_only and not had:
        return base, None
    disc = (base * Decimal(offer.discount_pct) / Decimal(100))
    price = (base - disc).quantize(Decimal("0.000001"))
    return (price if price > 0 else base), offer


async def list_active_subscriptions(db: AsyncSession) -> list[Subscription]:
    """Все активные подписки — для джобы напоминаний/продлений."""
    return list(
        (
            await db.execute(
                select(Subscription).where(Subscription.status == "active")
            )
        ).scalars().all()
    )


async def tariff_subscriber_count(db: AsyncSession, tariff_id: int) -> int:
    return int(
        (
            await db.execute(
                select(func.count(Subscription.id)).where(
                    Subscription.tariff_id == tariff_id,
                    Subscription.status == "active",
                )
            )
        ).scalar() or 0
    )


async def connect_channel(
    db: AsyncSession,
    *,
    owner_user_id: int,
    chat_id: int,
    chat_type: str,
    title: str,
    username: str | None = None,
    invite_link: str | None = None,
) -> SubChannel:
    """Подключает (или ре-активирует) канал/группу для автора. Один chat_id —
    одна запись; если канал уже подключён, обновляем метаданные/владельца."""
    existing = (
        await db.execute(select(SubChannel).where(SubChannel.chat_id == chat_id))
    ).scalars().first()
    if existing is not None:
        existing.owner_user_id = owner_user_id
        existing.chat_type = chat_type
        existing.title = title
        existing.username = username
        if invite_link:
            existing.invite_link = invite_link
        existing.is_active = True
        await db.commit()
        await db.refresh(existing)
        return existing
    channel = SubChannel(
        owner_user_id=owner_user_id,
        chat_id=chat_id,
        chat_type=chat_type,
        title=title,
        username=username,
        invite_link=invite_link,
    )
    db.add(channel)
    await db.commit()
    await db.refresh(channel)
    return channel


async def list_channels(db: AsyncSession, owner_user_id: int) -> list[SubChannel]:
    return list(
        (
            await db.execute(
                select(SubChannel)
                .where(
                    SubChannel.owner_user_id == owner_user_id,
                    SubChannel.is_active.is_(True),
                )
                .order_by(SubChannel.connected_at.asc())
            )
        ).scalars().all()
    )


async def get_channel(db: AsyncSession, channel_id: int) -> SubChannel | None:
    return (
        await db.execute(select(SubChannel).where(SubChannel.id == channel_id))
    ).scalars().first()


async def get_channel_by_chat(db: AsyncSession, chat_id: int) -> SubChannel | None:
    return (
        await db.execute(select(SubChannel).where(SubChannel.chat_id == chat_id))
    ).scalars().first()


async def disconnect_channel(db: AsyncSession, channel_id: int) -> None:
    channel = await get_channel(db, channel_id)
    if channel is not None:
        channel.is_active = False
        await db.commit()


async def channel_stats(db: AsyncSession, channel_id: int) -> dict:
    """Активные подписки, подписки за всё время, суммарный доход (USD)."""
    active = (
        await db.execute(
            select(func.count(Subscription.id)).where(
                Subscription.channel_id == channel_id,
                Subscription.status == "active",
            )
        )
    ).scalar() or 0
    total = (
        await db.execute(
            select(func.count(Subscription.id)).where(
                Subscription.channel_id == channel_id,
            )
        )
    ).scalar() or 0
    income = (
        await db.execute(
            select(func.coalesce(func.sum(Subscription.price_usd), 0)).where(
                Subscription.channel_id == channel_id,
            )
        )
    ).scalar() or Decimal("0")
    return {"active": int(active), "total": int(total), "income_usd": Decimal(str(income))}


async def list_my_subscriptions(db: AsyncSession, user_id: int) -> list[Subscription]:
    return list(
        (
            await db.execute(
                select(Subscription)
                .where(Subscription.subscriber_user_id == user_id)
                .order_by(Subscription.created_at.desc())
            )
        ).scalars().all()
    )
