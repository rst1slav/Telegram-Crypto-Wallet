"""
Настройки уведомлений пользователя.

Каждая категория уведомлений имеет состояние:
  • 'off'    — выключено (красная кнопка)
  • 'silent' — включено без звука (синяя кнопка)
  • 'on'     — включено со звуком (зелёная кнопка, дефолт)

Отсутствие строки в БД трактуется как 'on'. Ключи кошельков — 'wallet_<id>'.

Здесь только хранение/чтение настроек. Фактическое подавление/звук уведомлений
в сендерах (рассылки/рефералы/чеки/подписки) — отдельный шаг.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import NotificationSetting

DEFAULT_STATE = "on"
VALID_STATES = {"off", "silent", "on"}


async def get_states(db: AsyncSession, user_id: int, keys: list[str]) -> dict[str, str]:
    """Состояния для набора ключей; отсутствующие → DEFAULT_STATE ('on')."""
    if not keys:
        return {}
    rows = (await db.execute(
        select(NotificationSetting.key, NotificationSetting.state).where(
            NotificationSetting.user_id == user_id,
            NotificationSetting.key.in_(keys),
        )
    )).all()
    found = {k: s for k, s in rows}
    return {k: found.get(k, DEFAULT_STATE) for k in keys}


async def get_state(db: AsyncSession, user_id: int, key: str) -> str:
    return (await get_states(db, user_id, [key]))[key]


async def resolve(db: AsyncSession, user_id: int, key: str) -> tuple[bool, bool]:
    """(should_send, disable_notification) для ключа.

    off → (False, True) не слать; silent → (True, True) слать без звука;
    on → (True, False) слать со звуком."""
    st = await get_state(db, user_id, key)
    return (st != "off", st != "on")


async def set_state(db: AsyncSession, user_id: int, key: str, state: str) -> str:
    """Устанавливает состояние ключа. Возвращает применённое состояние."""
    if state not in VALID_STATES:
        state = DEFAULT_STATE
    row = (await db.execute(
        select(NotificationSetting).where(
            NotificationSetting.user_id == user_id,
            NotificationSetting.key == key,
        )
    )).scalar_one_or_none()
    if row is None:
        db.add(NotificationSetting(user_id=user_id, key=key, state=state))
    else:
        row.state = state
    await db.commit()
    return state
