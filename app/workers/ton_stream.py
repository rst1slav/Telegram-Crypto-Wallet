"""
Realtime-детект депозитов через TonAPI Streaming (SSE).

Подписываемся на транзакции всех активных кошельков
(GET /v2/sse/accounts/transactions?accounts=...). На каждое событие
{account_id, lt, tx_hash} — МГНОВЕННО синкаем именно этот кошелёк
(sync_transactions → запись в БД → notify_loop отправит пуш).

Это убирает задержку до ~5с (цикл поллера) — депозит виден сразу. Поллер
scheduler'а остаётся как fallback: ловит то, что пропущено при разрыве
соединения, новые кошельки до переподписки, и работает если SSE недоступен.
Дубли безопасны: sync_transactions идемпотентен (last_lt-гейт + уникальный
external_tx_id).
"""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.db.models import Account, AccountType
from app.db.session import SessionLocal
from app.services.ton_service import TonService
from app.services.tonapi_pool import next_key

log = logging.getLogger(__name__)

_ton = TonService()

# Лимит аккаунтов на одно SSE-соединение (длина URL + здравый смысл). Если
# активных кошельков больше — подписываемся на первые N, остальное добирает
# поллер. На больших объёмах стоит бить на несколько соединений.
_MAX_SSE_ACCOUNTS = 400
# Переподключаемся раз в N сек, чтобы подхватить новые/удалённые кошельки.
_RECONNECT_EVERY = 300.0


async def _active_addr_map() -> dict[str, Account]:
    """hash_hex(адрес) -> Account по всем активным TON-кошелькам."""
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(Account).where(
                    Account.is_active.is_(True),
                    Account.account_type == AccountType.TON_WALLET,
                )
            )
        ).scalars().all()
    m: dict[str, Account] = {}
    for a in rows:
        if a.external_ref:
            m[_ton._normalize(a.external_ref)] = a
    return m


async def _sync_account(acc: Account) -> None:
    try:
        async with SessionLocal() as db:
            await _ton.sync_transactions(db, acc)
    except Exception as exc:
        log.warning("sse sync acc=%s failed: %r", acc.id, exc)


async def run_account_stream(bot=None) -> None:
    """Вечный цикл: держит SSE-подписку, переподключается с бэкоффом."""
    s = get_settings()
    base = (s.ton_api_url or "https://tonapi.io/v2").rstrip("/")
    backoff = 1.0
    while True:
        try:
            addr_map = await _active_addr_map()
            if not addr_map:
                await asyncio.sleep(30)
                continue
            accounts = ",".join(
                a.external_ref for a in list(addr_map.values())[:_MAX_SSE_ACCOUNTS]
            )
            key = next_key() or ""
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            url = f"{base}/sse/accounts/transactions"
            # read=None — поток держим открытым; connect/write с таймаутом.
            timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    "GET", url, params={"accounts": accounts}, headers=headers,
                ) as resp:
                    if resp.status_code != 200:
                        backoff = min(60.0, max(2.0, backoff * 2))
                        log.warning("sse http %s — retry in %.0fs", resp.status_code, backoff)
                        await asyncio.sleep(backoff)
                        continue
                    backoff = 1.0
                    log.info("sse connected: %d accounts", len(addr_map))
                    loop = asyncio.get_event_loop()
                    started = loop.time()
                    async for line in resp.aiter_lines():
                        # Периодический реконнект ради свежего списка кошельков.
                        if loop.time() - started > _RECONNECT_EVERY:
                            log.info("sse periodic reconnect (refresh accounts)")
                            break
                        if not line or not line.startswith("data:"):
                            continue
                        payload = line[len("data:"):].strip()
                        if not payload or payload in ("heartbeat", "{}"):
                            continue
                        try:
                            data = json.loads(payload)
                        except Exception:
                            continue
                        acc_id = data.get("account_id")
                        if not acc_id:
                            continue
                        acc = addr_map.get(_ton._normalize(acc_id))
                        if acc is not None:
                            asyncio.create_task(_sync_account(acc))
        except asyncio.CancelledError:
            log.info("sse stream cancelled")
            raise
        except Exception as exc:
            backoff = min(60.0, max(1.0, backoff * 2))
            log.warning("sse loop error: %r — retry in %.0fs", exc, backoff)
            await asyncio.sleep(backoff)
