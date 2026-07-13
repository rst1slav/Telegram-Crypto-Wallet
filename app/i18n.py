"""
i18n facade.

Тексты переехали в languages/*.toml и обслуживаются `app.localization`.
Этот модуль оставлен для обратной совместимости — старый код импортирует
отсюда `t`, `display_ticker`, `get_user_lang`. Новый код может брать `t`
напрямую из app.localization и использовать `t.KEY` / `t.lang(code).KEY`.
"""
from __future__ import annotations

from app.localization import DEFAULT_LANG as _DEFAULT_LANG
from app.localization import SUPPORTED_LANGS as _SUPPORTED_LANGS
from app.localization import t as t  # noqa: F401  (re-export)

__all__ = [
    "t", "display_ticker", "get_user_lang", "supported_languages",
    "_DEFAULT_LANG", "_SUPPORTED_LANGS",
]


def supported_languages() -> set[str]:
    return set(_SUPPORTED_LANGS)


def display_ticker(sym: str | None) -> str:
    """UI-тикер монеты. После ребренда TON-монета показывается юзеру как
    «GRAM», но ВНУТРИ и on-chain символ остаётся «TON» (Currency.TON, TonAPI,
    парсинг ввода). Применять только в местах ОТОБРАЖЕНИЯ суммы/баланса/тикера,
    не в логике. Сеть/блокчейн/кошелёк/адрес «TON» не трогаем."""
    s = (sym or "").strip()
    return "GRAM" if s.upper() in ("TON", "GRAM") else s


def fmt_amount(value) -> str:
    """Сумма для ОТОБРАЖЕНИЯ без научной нотации и без хвостовых нулей.

    `Decimal("10").normalize()` даёт `Decimal('1E+1')` → в тексте «1E+1». Тут
    форматируем в фиксированную точку: 10 → "10", 10.500 → "10.5", 0.10 → "0.1".
    """
    from decimal import Decimal, InvalidOperation
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    s = format(d, "f")  # фиксированная точка, без экспоненты
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


async def get_user_lang(db, telegram_id: int) -> str:
    """Resolves the user's preferred language. Defaults to ru if not stored."""
    from sqlalchemy import select  # local to avoid module-level coupling
    from app.db.models import User

    row = (
        await db.execute(
            select(User.language).where(User.telegram_id == telegram_id).limit(1)
        )
    ).scalar_one_or_none()
    if not row:
        return _DEFAULT_LANG
    code = str(row).lower()
    return code if code in _SUPPORTED_LANGS else _DEFAULT_LANG
