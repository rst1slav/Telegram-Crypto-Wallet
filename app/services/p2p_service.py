"""
P2P Маркет — справочники и бизнес-хелперы.

Содержит:
  • каталог фиатных валют и способов оплаты (по валютам);
  • список криптовалют P2P;
  • генератор уникальных публичных ников и id объявлений/сделок;
  • расчёт статистики профиля и сводки отзывов.

Тексты способов оплаты НЕ локализуются (имена банков — собственные), берутся
напрямую из каталога. Всё остальное (заголовки, подписи) — через app.localization.
"""
from __future__ import annotations

import random
import re
import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    P2PAd, P2PBlacklist, P2PFavorite, P2PPaymentMethod, P2PProfile, P2PReview,
    P2PTrade, User,
)

# ---------------------------------------------------------------------------
# Лимиты и комиссии
# ---------------------------------------------------------------------------

# Объём объявления (в USD-эквиваленте).
P2P_MIN_VOLUME_USD: Decimal = Decimal("2")
P2P_MAX_VOLUME_USD: Decimal = Decimal("5000")

# Комиссии P2P. Покупка крипты — бесплатно; продажа — 1%, удерживается из суммы,
# которую получает покупатель (получатель крипты) при релизе из эскроу.
P2P_BUY_FEE_PCT: Decimal = Decimal("0")
P2P_SELL_FEE_PCT: Decimal = Decimal("0.01")


# ---------------------------------------------------------------------------
# Тихие часы (объявления скрыты из маркета в заданном окне локального времени)
# ---------------------------------------------------------------------------

# Формат ввода: "12:30-19:00" (часы 0–23, минуты 0–59, дефис-разделитель).
_QUIET_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def parse_quiet_hours(raw: str) -> tuple[int, int] | None:
    """'HH:MM-HH:MM' → (минуты_от, минуты_до) или None при невалидном вводе.
    Одинаковые концы (пустое/полное окно) считаем невалидными."""
    m = _QUIET_RE.match(raw or "")
    if not m:
        return None
    h1, m1, h2, m2 = (int(x) for x in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        return None
    a, b = h1 * 60 + m1, h2 * 60 + m2
    if a == b:
        return None
    return a, b


def fmt_quiet_hours(q_from: int, q_to: int) -> str:
    """(минуты, минуты) → 'HH:MM-HH:MM'."""
    return f"{q_from // 60:02d}:{q_from % 60:02d}-{q_to // 60:02d}:{q_to % 60:02d}"


def _local_minutes_now(tz_name: str | None) -> int:
    """Текущее время в часовом поясе юзера, в минутах от полуночи."""
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:
        tz = ZoneInfo("UTC")
    now = datetime.now(tz)
    return now.hour * 60 + now.minute


def in_quiet_window(now_min: int, q_from: int, q_to: int) -> bool:
    """now_min внутри окна [q_from, q_to)? Поддержка перехода через полночь."""
    if q_from <= q_to:
        return q_from <= now_min < q_to
    return now_min >= q_from or now_min < q_to  # окно через полночь, напр. 22:00-07:00


def is_quiet_now(q_from: int | None, q_to: int | None, tz_name: str | None) -> bool:
    """Сейчас тихие часы у юзера (по его локальному tz)? None/None = выключено."""
    if q_from is None or q_to is None:
        return False
    return in_quiet_window(_local_minutes_now(tz_name), q_from, q_to)


# ---------------------------------------------------------------------------
# Справочники
# ---------------------------------------------------------------------------

# Фиатные валюты, поддерживаемые P2P Маркетом (порядок = порядок кнопок).
P2P_CURRENCIES: list[str] = ["USD", "EUR", "RUB", "UAH", "KZT", "BYN", "UZS"]

# Криптовалюты по умолчанию (TON отображается как GRAM через display_ticker).
P2P_CRYPTOS: list[str] = ["USDT", "TON", "NOT", "MAJOR"]

# Способы оплаты по валютам: (method_key, label). Первый элемент для RUB —
# СБП (универсальный), он выносится наверх отдельной строкой в UI.
PAYMENT_METHODS: dict[str, list[tuple[str, str]]] = {
    "RUB": [
        ("sbp", "СБП"),
        ("sber", "Сбербанк"),
        ("tbank", "Т-Банк"),
        ("alfa", "Альфа-Банк"),
        ("vtb", "ВТБ"),
        ("gazprom", "Газпромбанк"),
        ("rosbank", "Росбанк"),
        ("ozon", "OZON Банк"),
        ("mts", "МТС Банк"),
        ("yandex", "Яндекс Pay"),
        ("yoomoney", "ЮMoney"),
        ("raif_ru", "Райффайзен"),
    ],
    "UAH": [
        ("mono", "Монобанк"),
        ("privat", "Приватбанк"),
        ("pumb", "ПУМБ"),
        ("otp_ua", "OTP Банк"),
        ("oschad", "Ощадбанк"),
        ("alfa_ua", "Альфа-Банк"),
        ("ukrsib", "Укрсиббанк"),
        ("sense", "Сенс Банк"),
    ],
    "USD": [
        ("swift", "SWIFT"),
        ("wise", "Wise"),
        ("paypal", "PayPal"),
        ("revolut", "Revolut"),
    ],
    "EUR": [
        ("sepa", "SEPA"),
        ("wise", "Wise"),
        ("paypal", "PayPal"),
        ("revolut", "Revolut"),
    ],
    "KZT": [
        ("kaspi", "Kaspi"),
        ("halyk", "Halyk Bank"),
        ("bcc", "БЦК"),
        ("jusan", "Jusan"),
        ("freedom", "Freedom Bank"),
    ],
    "BYN": [
        ("belarusbank", "Беларусбанк"),
        ("mtbank", "MTBank"),
        ("alfa_by", "Альфа-Банк"),
        ("belagro", "Белагропромбанк"),
    ],
    "UZS": [
        ("uzcard", "Uzcard"),
        ("humo", "Humo"),
        ("click", "Click"),
        ("payme", "Payme"),
    ],
}

# СБП-подобные «универсальные» ключи, которые показываем наверху отдельной строкой.
_TOP_METHOD_KEYS = {"sbp", "sepa"}


def methods_for_currency(currency: str) -> list[tuple[str, str]]:
    return PAYMENT_METHODS.get(currency.upper(), [])


def method_label(method_key: str) -> str:
    """Человекочитаемое имя способа оплаты по ключу (ищем по всем валютам).

    Композитный СБП-ключ `sbp_<bank>` рендерится как «СБП · <Банк>»."""
    if method_key.startswith("sbp_"):
        return f"СБП · {method_label(method_key[4:])}"
    for methods in PAYMENT_METHODS.values():
        for key, label in methods:
            if key == method_key:
                return label
    return method_key


def sbp_banks() -> list[tuple[str, str]]:
    """Банки/кошельки, доступные для приёма через СБП (все RUB-методы кроме самого СБП)."""
    return [(k, lbl) for k, lbl in PAYMENT_METHODS.get("RUB", []) if k != "sbp"]


def is_valid_method(currency: str, method_key: str) -> bool:
    """True если `method_key` принадлежит каталогу способов валюты `currency`.

    Защита от кросс-валютных реквизитов (напр. украинский «Монобанк» на USD):
    callback-данные приходят от клиента и им нельзя доверять. Композитный
    СБП-ключ `sbp_<bank>` валиден только там, где есть базовый `sbp` (RUB), и
    только для банка из `sbp_banks()`."""
    cur = (currency or "").upper()
    valid = {k for k, _ in PAYMENT_METHODS.get(cur, [])}
    if method_key in valid:
        return True
    if method_key.startswith("sbp_") and "sbp" in valid:
        bank = method_key[4:]
        return any(k == bank for k, _ in sbp_banks())
    return False


def top_method_keys() -> set[str]:
    return set(_TOP_METHOD_KEYS)


# ---------------------------------------------------------------------------
# Генерация ников и id
# ---------------------------------------------------------------------------

_ADJECTIVES = [
    "Silent", "Swift", "Golden", "Iron", "Dark", "Brave", "Wild", "Cosmic",
    "Frozen", "Neon", "Crystal", "Shadow", "Storm", "Silver", "Midnight",
    "Blazing", "Ancient", "Marble", "Dusty", "Velvet", "Girlish", "Rusty",
    "Lucky", "Royal", "Hidden", "Lone", "Bright", "Quiet", "Bold", "Noble",
]
_NOUNS = [
    "Fox", "Eagle", "Wolf", "Tiger", "Bear", "Hawk", "Phoenix", "Dragon",
    "Viper", "Lynx", "Falcon", "Raven", "Cobra", "Puma", "Stilt", "Finch",
    "Osprey", "Gecko", "Dingo", "Oryx", "Otter", "Heron", "Marten", "Bison",
    "Crane", "Ibis", "Jackal", "Kite", "Mantis", "Newt",
]


async def _nickname_taken(db: AsyncSession, nick: str) -> bool:
    row = (await db.execute(
        select(P2PProfile.id).where(P2PProfile.nickname == nick).limit(1)
    )).first()
    return row is not None


async def generate_nickname(db: AsyncSession) -> str:
    """Случайный двусловный ник «AdjNoun», уникальный по БД."""
    for _ in range(40):
        nick = f"{random.choice(_ADJECTIVES)} {random.choice(_NOUNS)}"
        if not await _nickname_taken(db, nick):
            return nick
    # На всякий случай — добавим суффикс.
    return f"{random.choice(_ADJECTIVES)} {random.choice(_NOUNS)} {secrets.randbelow(9999)}"


def gen_ad_public_id() -> str:
    return "PA" + str(secrets.randbelow(900000) + 100000)


def gen_trade_public_id() -> str:
    return "D" + str(secrets.randbelow(900000000) + 100000000)


# ---------------------------------------------------------------------------
# Профиль
# ---------------------------------------------------------------------------

async def ensure_profile(db: AsyncSession, user: User) -> P2PProfile:
    """Вернуть P2P-профиль юзера, создав при первом обращении (со случайным ником)."""
    profile = (await db.execute(
        select(P2PProfile).where(P2PProfile.user_id == user.id).limit(1)
    )).scalars().first()
    if profile is None:
        nick = await generate_nickname(db)
        profile = P2PProfile(user_id=user.id, nickname=nick, display_currency="USD")
        db.add(profile)
        await db.commit()
        await db.refresh(profile)
    return profile


async def get_profile(db: AsyncSession, user_id: int) -> P2PProfile | None:
    return (await db.execute(
        select(P2PProfile).where(P2PProfile.user_id == user_id).limit(1)
    )).scalars().first()


async def get_profile_by_id(db: AsyncSession, profile_id: int) -> P2PProfile | None:
    """P2P-профиль по его публичному P2P-id (присваивается при первом входе
    в раздел, последователен, переносим — привязка к user_id отдельная)."""
    return (await db.execute(
        select(P2PProfile).where(P2PProfile.id == profile_id).limit(1)
    )).scalars().first()


async def public_id_for_user(db: AsyncSession, user_id: int) -> int | None:
    """Публичный P2P-id юзера (id его профиля) или None, если не входил в P2P."""
    prof = await get_profile(db, user_id)
    return prof.id if prof else None


# ---------------------------------------------------------------------------
# Статистика
# ---------------------------------------------------------------------------

_PERIOD_DAYS = {"30d": 30, "90d": 90, "all": None}


async def compute_stats(db: AsyncSession, user_id: int, period: str = "30d") -> dict:
    """Статистика торговли за период.

    Возвращает: trades (всего за период), completed, completion_pct,
    total_usd, avg_pay_seconds, avg_release_seconds, first_trade_at.
    Пока сделок нет — поля нулевые/None (рынок ещё не запущен)."""
    days = _PERIOD_DAYS.get(period)
    conds = [
        (P2PTrade.initiator_id == user_id) | (P2PTrade.counterpart_id == user_id),
    ]
    if days is not None:
        conds.append(P2PTrade.created_at >= datetime.utcnow() - timedelta(days=days))

    total = (await db.execute(
        select(func.count(P2PTrade.id)).where(*conds)
    )).scalar() or 0
    completed = (await db.execute(
        select(func.count(P2PTrade.id)).where(*conds, P2PTrade.status == "completed")
    )).scalar() or 0
    total_usd = (await db.execute(
        select(func.coalesce(func.sum(P2PTrade.amount_fiat), 0)).where(
            *conds, P2PTrade.status == "completed", P2PTrade.fiat_currency == "USD",
        )
    )).scalar() or 0
    avg_pay = (await db.execute(
        select(func.avg(P2PTrade.pay_seconds)).where(*conds, P2PTrade.pay_seconds.isnot(None))
    )).scalar()
    avg_rel = (await db.execute(
        select(func.avg(P2PTrade.release_seconds)).where(*conds, P2PTrade.release_seconds.isnot(None))
    )).scalar()

    profile = await get_profile(db, user_id)
    return {
        "trades": int(total),
        "completed": int(completed),
        "completion_pct": (round(completed / total * 100) if total else None),
        "total_usd": Decimal(total_usd),
        "avg_pay_seconds": (int(avg_pay) if avg_pay is not None else None),
        "avg_release_seconds": (int(avg_rel) if avg_rel is not None else None),
        "first_trade_at": (profile.first_trade_at if profile else None),
    }


async def review_summary(db: AsyncSession, user_id: int) -> dict:
    """Сводка отзывов: pos, neg, total, pct (доля позитивных)."""
    pos = (await db.execute(
        select(func.count(P2PReview.id)).where(
            P2PReview.reviewee_id == user_id, P2PReview.rating == "pos")
    )).scalar() or 0
    neg = (await db.execute(
        select(func.count(P2PReview.id)).where(
            P2PReview.reviewee_id == user_id, P2PReview.rating == "neg")
    )).scalar() or 0
    total = pos + neg
    return {
        "pos": int(pos),
        "neg": int(neg),
        "total": int(total),
        "pct": (round(pos / total * 100) if total else None),
    }


async def ad_count(db: AsyncSession, user_id: int, only_active: bool = False) -> int:
    conds = [P2PAd.user_id == user_id]
    if only_active:
        conds.append(P2PAd.status.in_(["active", "hidden"]))
    return int((await db.execute(
        select(func.count(P2PAd.id)).where(*conds)
    )).scalar() or 0)


# ---------------------------------------------------------------------------
# Чёрный список / избранное
# ---------------------------------------------------------------------------

async def is_blocked(db: AsyncSession, user_id: int, other_id: int) -> bool:
    row = (await db.execute(
        select(P2PBlacklist.id).where(
            P2PBlacklist.user_id == user_id,
            P2PBlacklist.blocked_user_id == other_id,
        ).limit(1)
    )).first()
    return row is not None


async def is_favorite(db: AsyncSession, user_id: int, other_id: int) -> bool:
    row = (await db.execute(
        select(P2PFavorite.id).where(
            P2PFavorite.user_id == user_id,
            P2PFavorite.favorite_user_id == other_id,
        ).limit(1)
    )).first()
    return row is not None


async def toggle_block(db: AsyncSession, user_id: int, other_id: int) -> bool:
    """Переключить блокировку. Возвращает новое состояние (True=заблокирован)."""
    existing = (await db.execute(
        select(P2PBlacklist).where(
            P2PBlacklist.user_id == user_id,
            P2PBlacklist.blocked_user_id == other_id,
        ).limit(1)
    )).scalars().first()
    if existing:
        await db.delete(existing)
        await db.commit()
        return False
    db.add(P2PBlacklist(user_id=user_id, blocked_user_id=other_id))
    await db.commit()
    return True


async def toggle_favorite(db: AsyncSession, user_id: int, other_id: int) -> bool:
    """Переключить избранное. Возвращает новое состояние (True=в избранном)."""
    existing = (await db.execute(
        select(P2PFavorite).where(
            P2PFavorite.user_id == user_id,
            P2PFavorite.favorite_user_id == other_id,
        ).limit(1)
    )).scalars().first()
    if existing:
        await db.delete(existing)
        await db.commit()
        return False
    db.add(P2PFavorite(user_id=user_id, favorite_user_id=other_id))
    await db.commit()
    return True


def fmt_duration(seconds: int | None) -> str | None:
    """Человекочитаемый средний срок: «менее минуты» / «~2 мин» / «~1 ч»."""
    if seconds is None:
        return None
    if seconds < 60:
        return "менее минуты"
    if seconds < 3600:
        return f"~{round(seconds / 60)} мин"
    return f"~{round(seconds / 3600)} ч"
