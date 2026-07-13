"""
TTL-tracked "ожидаем следующее сообщение от юзера" состояние.

Контекст: бот часто просит юзера прислать текстом название канала / seed-фразу /
адрес / комментарий и т.д. Это состояние держится в in-memory сетах/словарях
вроде `_pending_field`, `_pending_send_addr`, `_pending_crypto_*`.

Без TTL, если юзер открыл диалог («введите канал») и забил — следующее
случайное сообщение через час/день/неделю съедается этим pending'ом
как канал. Юзер злится, в БД мусор.

Этот helper хранит per-uid timestamp последнего входа в pending-state.
Через PENDING_TTL без follow-up state считается просроченным.

Использование:
  - При установке pending (any) → call `mark(uid)`.
  - При consume-handler → first check `if not fresh(uid): return` и
    параллельно сбросить связанные in-memory дикты для этого uid.
  - При успешном consume / cancel → call `clear(uid)`.
"""
from __future__ import annotations

import time
from typing import Callable

PENDING_TTL = 3600.0  # 1 час

# uid → unix timestamp последнего входа в pending state
_started: dict[int, float] = {}

# Регистр «отменителей» pending-input: каждый модуль с состоянием «жду
# следующее сообщение» регистрирует функцию fn(uid), которая чистит его
# локальные дикты ожидания. cancel_all() прогоняет их все.
#
# Зачем: pending-стейт раньше сбрасывался только по успеху/отмене/TTL. Если
# юзер открыл «введите канал», а потом УШЁЛ в другое меню (нажал кнопку) и
# прислал не относящийся к делу текст/пересыл — stale-стейт его съедал
# («Не удалось добавить…»). Теперь любое нажатие кнопки (callback) или команда
# вызывает cancel_all и снимает ожидание — а кнопка-приглашение ввода ставит
# его заново уже после отмены (middleware-outer отрабатывает раньше хендлера).
_cancelers: list[Callable[[int], None]] = []


def register_canceler(fn: Callable[[int], None]) -> None:
    """Зарегистрировать чистильщик pending-input дикта модуля."""
    _cancelers.append(fn)


def cancel_all(uid: int) -> None:
    """Снять все «жду следующее сообщение» состояния юзера (навигация/команда)."""
    for fn in _cancelers:
        try:
            fn(uid)
        except Exception:
            pass
    _started.pop(uid, None)


def mark(uid: int) -> None:
    """Зафиксировать «юзер вошёл в pending-input state сейчас»."""
    _started[uid] = time.time()


def fresh(uid: int) -> bool:
    """True если uid находится в свежем pending-state (< TTL). Просроченные
    автоматически выкидываются из словаря timestamp'ов (но НЕ из тех
    словарей куда состояние писалось — это забота вызывающего)."""
    ts = _started.get(uid)
    if ts is None:
        return False
    if time.time() - ts > PENDING_TTL:
        _started.pop(uid, None)
        return False
    return True


def clear(uid: int) -> None:
    """Сброс pending-mark. Вызывать когда вход успешно обработан или отменён."""
    _started.pop(uid, None)
