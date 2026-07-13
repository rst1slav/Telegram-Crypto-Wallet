"""
Пул TonAPI-ключей с round-robin + cooldown на 429.

Юзается так:
  from app.services.tonapi_pool import next_key, mark_429
  key = next_key()  # None если ключей нет вообще
  ...sending request with Bearer key...
  if response 429: mark_429(key)  # ключ на 60с в холодильник

Источники ключей:
  • TON_API_KEYS — comma-separated список (предпочтительный)
  • TON_API_KEY — single (back-compat)

Тред-сейф через threading.Lock (httpx asyncio юзает thread executor для
DNS, плюс scheduler может тикнуть параллельно с handler'ом).
"""

from __future__ import annotations

import os
import threading
import time


class TonApiKeyPool:
    def __init__(self) -> None:
        self.keys: list[str] = self._load_keys()
        self._cooldown: dict[str, float] = {}
        self._idx: int = 0
        self._lock = threading.Lock()

    @staticmethod
    def _load_keys() -> list[str]:
        import logging
        log = logging.getLogger(__name__)

        os_multi = (os.getenv("TON_API_KEYS", "") or "").strip()
        os_single = (os.getenv("TON_API_KEY", "") or "").strip()

        cfg_multi = ""
        cfg_single = ""
        try:
            from app.config import get_settings
            s = get_settings()
            cfg_multi = (getattr(s, "ton_api_keys", "") or "").strip()
            cfg_single = (getattr(s, "ton_api_key", "") or "").strip()
        except Exception as exc:
            log.warning("tonapi_pool: get_settings failed: %r", exc)

        # Берём из env, если есть — иначе из Settings (.env).
        raw_multi = os_multi or cfg_multi
        single = os_single or cfg_single

        log.info(
            "tonapi_pool init: os_multi=%d os_single=%d cfg_multi=%d cfg_single=%d → using multi=%d single=%d",
            len(os_multi), len(os_single), len(cfg_multi), len(cfg_single),
            len(raw_multi), len(single),
        )

        seen: set[str] = set()
        out: list[str] = []
        for source in (raw_multi, single):
            if not source:
                continue
            for piece in source.replace("\n", ",").split(","):
                k = piece.strip()
                if k and k not in seen:
                    seen.add(k)
                    out.append(k)
        log.info("tonapi_pool init: loaded %d keys", len(out))
        return out

    def has_any(self) -> bool:
        return bool(self.keys)

    def count(self) -> int:
        return len(self.keys)

    def next_key(self) -> str | None:
        """Возвращает следующий доступный ключ (не в cooldown) или None."""
        if not self.keys:
            return None
        now = time.time()
        with self._lock:
            n = len(self.keys)
            for _ in range(n):
                key = self.keys[self._idx]
                self._idx = (self._idx + 1) % n
                unlock_at = self._cooldown.get(key, 0)
                if unlock_at <= now:
                    return key
            return None

    def best_key(self) -> str | None:
        """Ключ для ПРИОРИТЕТНОЙ операции (например, отправки перевода).

        Сначала обычная ротация (доступный ключ не в cooldown). Если ВСЕ ключи
        в cooldown — возвращает тот, у кого cooldown истекает раньше всех, а не
        None: для разовой важной операции «остывающий» ключ много лучше, чем
        бесключевой free-tier запрос (он гарантированно ловит 429). None только
        если ключей нет вообще.
        """
        if not self.keys:
            return None
        now = time.time()
        with self._lock:
            n = len(self.keys)
            for _ in range(n):
                key = self.keys[self._idx]
                self._idx = (self._idx + 1) % n
                if self._cooldown.get(key, 0) <= now:
                    return key
            return min(self.keys, key=lambda k: self._cooldown.get(k, 0))

    def mark_429(self, key: str, cooldown_sec: float = 60.0) -> None:
        """Помещает ключ в cooldown — следующие next_key() его пропустят."""
        if not key:
            return
        with self._lock:
            self._cooldown[key] = time.time() + cooldown_sec


_pool = TonApiKeyPool()


def next_key() -> str | None:
    return _pool.next_key()


def best_key() -> str | None:
    return _pool.best_key()


def mark_429(key: str | None) -> None:
    if key:
        _pool.mark_429(key)


def has_any() -> bool:
    return _pool.has_any()


def count() -> int:
    return _pool.count()
