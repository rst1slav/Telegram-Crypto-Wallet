"""
Глобальный троттлинг исходящих вызовов Telegram Bot API + приоритеты + ретрай.

Зачем: у бота жёсткие лимиты Telegram (~30 сообщений/с глобально, 1/с в один
чат). Под всплеском (массовые уведомления о депозитах из notify_loop, виральный
чек с правкой inline-сообщений и карточками, рассылки) бот легко упирается в
429 FloodWait — часть вызовов начинает падать/задерживаться.

Решение — session-middleware на КАЖДЫЙ запрос к API:
  • Приоритетная очередь допуска: один «пейсер» выдаёт слоты не чаще RATE/с
    (по умолчанию 25 < лимита 30). Интерактивные ответы (нажатия кнопок,
    команды) идут с ВЫСОКИМ приоритетом по умолчанию и обгоняют массовые
    рассылки/уведомления, обёрнутые в `low_priority()`. Так под всплеском
    рассылки не «затыкают» отклик на действия живых юзеров.
  • при TelegramRetryAfter (FloodWait) — ждём указанный сервером retry_after и
    повторяем (до нескольких раз), а не теряем сообщение.

Использование приоритета в фоновых рассыльщиках:

    from app.bot.throttle import low_priority
    with low_priority():
        await bot.send_message(...)   # уйдёт после интерактивных
"""
from __future__ import annotations

import asyncio
import itertools
import time
from contextlib import contextmanager
from contextvars import ContextVar

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType

# Приоритет текущего исходящего вызова: меньше = важнее. 0 — интерактив (дефолт),
# 10 — массовые рассылки/фоновые уведомления.
_PRIO_INTERACTIVE = 0
_PRIO_BULK = 10
_send_priority: ContextVar[int] = ContextVar("send_priority", default=_PRIO_INTERACTIVE)


@contextmanager
def low_priority():
    """Понизить приоритет всех исходящих вызовов внутри блока (для рассылок и
    фоновых уведомлений). ContextVar держится через await в той же таске."""
    token = _send_priority.set(_PRIO_BULK)
    try:
        yield
    finally:
        _send_priority.reset(token)


class ThrottleMiddleware(BaseRequestMiddleware):
    def __init__(self, rate_per_sec: float = 25.0, max_retries: int = 5) -> None:
        self._min_interval = 1.0 / max(1.0, rate_per_sec)
        self._max_retries = max_retries
        self._counter = itertools.count()
        self._queue: asyncio.PriorityQueue | None = None
        self._pacer: asyncio.Task | None = None
        self._next_slot = 0.0

    def _ensure_pacer(self) -> asyncio.PriorityQueue:
        # Ленивая инициализация в рамках работающего loop'а (middleware создаётся
        # до старта polling). Однопоточный event-loop → проверка без лока безопасна.
        if self._queue is None:
            self._queue = asyncio.PriorityQueue()
        if self._pacer is None or self._pacer.done():
            self._pacer = asyncio.create_task(self._run())
        return self._queue

    async def _run(self) -> None:
        """Единственный пейсер: выдаёт допуск не чаще RATE/с, по приоритету."""
        assert self._queue is not None
        while True:
            _prio, _seq, fut = await self._queue.get()
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._min_interval
            delay = slot - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            if not fut.done():
                fut.set_result(None)

    async def _acquire_slot(self, priority: int) -> None:
        queue = self._ensure_pacer()
        fut = asyncio.get_running_loop().create_future()
        await queue.put((priority, next(self._counter), fut))
        await fut

    async def __call__(self, make_request, bot: Bot, method: TelegramMethod[TelegramType]):
        priority = _send_priority.get()
        last_exc: Exception | None = None
        for _attempt in range(self._max_retries):
            await self._acquire_slot(priority)
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as exc:
                # Telegram сам сказал, сколько ждать — ждём и повторяем.
                last_exc = exc
                await asyncio.sleep(exc.retry_after + 0.5)
        # Исчерпали ретраи — пробрасываем последний FloodWait.
        if last_exc is not None:
            raise last_exc
