import asyncio
from datetime import datetime
from decimal import Decimal

import httpx
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Account, AccountType, Currency, Transaction, TransactionType
from app.services.normalization import (
    get_or_create_address,
    get_or_create_category,
    get_or_create_jetton,
)

# Transaction.amount — Numeric(14,2): |amount| < 10^12. Скам-джеттоны прилетают
# с гигантским количеством (10^15+) и рушат весь синк аккаунта на INSERT'е
# (NumericValueOutOfRangeError). Клампим магнитуду под потолок колонки — сама
# запись (для истории) сохраняется, аналитика по скаму всё равно бессмысленна.
_MAX_TX_AMOUNT = Decimal("9999999999.99")


def _clamp_tx_amount(amount: Decimal) -> Decimal:
    try:
        if amount > _MAX_TX_AMOUNT:
            return _MAX_TX_AMOUNT
        if amount < -_MAX_TX_AMOUNT:
            return -_MAX_TX_AMOUNT
    except Exception:
        return Decimal("0")
    return amount


# === LiteBalancer singleton (pytoniq) ===
# Phase B нормализации: чтения on-chain состояния идут через публичные
# liteservers ton.org вместо TonAPI. TonapiClient → TonAPI HTTP API → free 1 RPS.
# LiteBalancer → прямой liteserver через TCP, без rate-limit'ов (но публичные
# серверы иногда тупят, поэтому есть fallback на TonAPI у вызывающих).
#
# Singleton экономит ~1-2с на каждом запросе (cold-start LiteBalancer стоит
# ~1.5с, а профиль вызывает get_live_balance_ton N раз параллельно).
_lite_balancer: "object | None" = None  # tonutils.clients.LiteBalancer
_lite_balancer_lock = asyncio.Lock()


async def _get_lite_balancer():
    """Lazy + auto-reconnect singleton для LiteBalancer."""
    global _lite_balancer
    lb = _lite_balancer
    if lb is not None and getattr(lb, "connected", False):
        return lb
    async with _lite_balancer_lock:
        lb = _lite_balancer
        if lb is not None and getattr(lb, "connected", False):
            return lb
        from tonutils.clients import LiteBalancer
        from ton_core.contrib.types import NetworkGlobalID
        new = LiteBalancer.from_network_config(
            NetworkGlobalID.MAINNET,
            request_timeout=10.0,
            client_request_timeout=4.0,
        )
        await new.connect()
        _lite_balancer = new
        return _lite_balancer


async def _lite_get_balance_nano(address: str) -> int | None:
    """Native TON balance через liteserver. None если не вышло."""
    try:
        lb = await _get_lite_balancer()
        account, _ = await lb.get_account_state(address)
        if account is None:
            return 0
        balance = getattr(getattr(account, "storage", None), "balance", None)
        grams = getattr(balance, "grams", None)
        return int(grams) if grams is not None else None
    except Exception:
        return None


# Per-account кеш последнего LT, который мы видели в успешном TonAPI-фетче.
# Phase D hybrid: scheduler полит current_lt через liteserver, и только если
# он > кешированного — идёт в TonAPI за событиями.
_last_seen_lt: dict[int, int] = {}

# Кеш get_jettons_detailed per wallet (key = external_ref). TTL 12 часов —
# балансы и USD-курсы жетонов из TonAPI ответа кешируются надолго чтобы НЕ
# дёргать TonAPI на каждый рендер профиля. Когда sync обнаруживает реальную
# активность на этом кошельке (новые транзы), кеш инвалидируется чтобы
# следующий рендер увидел свежие балансы.
_JETTONS_DETAILED_CACHE: dict[str, tuple[list[dict], float]] = {}
_JETTONS_DETAILED_TTL = 12 * 3600.0  # 12 часов


async def _lite_get_last_lt(address: str) -> int | None:
    """
    Возвращает last_trans_lt (logical time последней транзакции) аккаунта.
    Любая активность (income TON, jetton notification, send, deploy) монотонно
    инкрементирует это значение. None если liteserver не отвечает.

    Phase D: scheduler сначала проверяет «изменилось ли last_lt с прошлого
    тика», и только если ДА — идёт в TonAPI за деталями (events). 95%
    тиков (когда ничего не происходит) не дёргают TonAPI вообще.
    """
    try:
        lb = await _get_lite_balancer()
        _, shard = await lb.get_account_state(address)
        lt = getattr(shard, "last_trans_lt", None)
        return int(lt) if lt is not None else None
    except Exception:
        return None


# Whitelist жетонов, поддерживаемых ботом (master_address, ticker, decimals).
# Балансы читаются напрямую с liteserver (без TonAPI 1 RPS), цены: стейблы 1:1,
# остальные — через DeDust (p2p_rate_service.crypto_usd_price). Это держит
# балансы/цены жетонов вне TonAPI (он остаётся лишь аварийным fallback, если
# liteserver не ответил). Off-whitelist жетоны не отображаются — бот всё равно
# умеет отправлять только эти (см. send_service.JETTON_MASTERS).
_JETTONS_WHITELIST: list[tuple[str, str, int]] = [
    ("EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs", "USDT", 6),
    ("EQB-MPwrd1G6WKNkLz_VnV6WqBDd142KMQv-g1O-8QUA3728", "USDC", 6),
    ("EQAvlWFDxGF2lXm67y4yzC17wYKD9A0guwPkMs1gOsM__NOT", "NOT", 9),
]
# Только стейблы — для функций, считающих исключительно 1:1-USD балансы.
_STABLE_JETTONS_WHITELIST: list[tuple[str, str, int]] = [
    w for w in _JETTONS_WHITELIST if w[1] in {"USDT", "USDC"}
]


async def _lite_get_jetton_balance_minor(owner: str, master: str) -> int | None:
    """
    Возвращает баланс жетона у owner в minor units (с учётом decimals).
    Делает 2 round-trip'а на liteserver:
      1) get_wallet_address(owner) на jetton-master → jetton-wallet address юзера
      2) get_wallet_data на jetton-wallet → [balance, owner, master, code]
    Если jetton-wallet не существует — баланс 0 (но TVL bytes get-method
    падает с AddressError, обрабатываем как 0).
    """
    try:
        from pytoniq_core import Address, begin_cell
        lb = await _get_lite_balancer()
        owner_cell = begin_cell().store_address(Address(owner)).end_cell()
        res = await lb.run_get_method(
            master, "get_wallet_address", [owner_cell.begin_parse()],
        )
        if not res:
            return 0
        wallet_addr = res[0]
        try:
            data = await lb.run_get_method(wallet_addr, "get_wallet_data", [])
        except Exception:
            # wallet contract не задеплоен (юзер ни разу не получал/не
            # отправлял этот жетон) → баланс 0.
            return 0
        if not data:
            return 0
        return int(data[0] or 0)
    except Exception:
        return None


async def _lite_get_stable_balances(owner: str) -> list[tuple[str, Decimal]] | None:
    """
    Параллельно читает баланс каждого стейбла из whitelist через liteserver.
    Возвращает список (symbol, amount_in_units) с положительными балансами.
    None — если хоть один запрос упал (включая отказ liteserver'а полностью).
    """
    async def _one(master: str, sym: str, dec: int) -> tuple[str, Decimal] | None:
        nano = await _lite_get_jetton_balance_minor(owner, master)
        if nano is None:
            raise RuntimeError(f"lite balance failed for {sym}")
        amt = Decimal(nano) / Decimal(10 ** dec)
        return (sym, amt) if amt > 0 else None

    try:
        results = await asyncio.gather(
            *(_one(m, s, d) for m, s, d in _STABLE_JETTONS_WHITELIST),
            return_exceptions=False,
        )
    except Exception:
        return None
    return [r for r in results if r is not None]


async def _lite_get_whitelist_balances(
    owner: str,
) -> list[tuple[str, Decimal, int, str]] | None:
    """
    Балансы ВСЕХ whitelist-жетонов (USDT/USDC/NOT) через liteserver.
    Возвращает [(symbol, amount, decimals, master), ...] (включая нулевые —
    фильтрует вызывающий). None — если хоть один lite-запрос упал (тогда
    вызывающий падает в TonAPI-fallback).
    """
    async def _one(master: str, sym: str, dec: int):
        nano = await _lite_get_jetton_balance_minor(owner, master)
        if nano is None:
            raise RuntimeError(f"lite balance failed for {sym}")
        return (sym, Decimal(nano) / Decimal(10 ** dec), dec, master)

    try:
        results = await asyncio.gather(
            *(_one(m, s, d) for m, s, d in _JETTONS_WHITELIST),
            return_exceptions=False,
        )
    except Exception:
        return None
    return list(results)


STABLECOIN_SYMBOLS = {"USDT", "USDC", "DAI", "BUSD", "TUSD", "USD₮"}

# Кошелёк, куда уходят сервисные комиссии бота. Транзакции на него в истории
# не показываем отдельной строкой — их сумма сливается с основной транзакцией
# отправки (если та была недавно). Дублируем строку из send_service, чтобы
# не тянуть тяжёлый tonutils-импорт в этот модуль.
_FEE_WALLET_ADDR = "UQCtzdgIU-KmAY62L3Sis-EjHExNNTtmyeeQbTt7GCAZGfNx"

# Module-level TON/USD cache. Filled by TonService.ton_price_usd; the
# 5-minute TTL is checked inside that method.
_TON_PRICE_CACHE: dict[str, object] = {"value": None, "ts": 0}


# Единый переиспользуемый httpx-клиент. Раньше каждый запрос создавал НОВЫЙ
# httpx.AsyncClient → ssl.create_default_context() (парсинг всего CA-бандла)
# на каждый вызов. На фоне sync'а по всем кошелькам каждые 5с это жгло ~80% CPU
# и тормозило event-loop (отклик кнопок). Один клиент = один SSL-контекст +
# keep-alive пул соединений. Headers/timeout передаём по-запросно.
_SHARED_HTTP: httpx.AsyncClient | None = None


def _shared_http() -> httpx.AsyncClient:
    global _SHARED_HTTP
    if _SHARED_HTTP is None or _SHARED_HTTP.is_closed:
        _SHARED_HTTP = httpx.AsyncClient()
    return _SHARED_HTTP


class TonService:
    def __init__(self) -> None:
        self.settings = get_settings()

    def _tonapi_headers(self) -> dict[str, str]:
        """Auth-headers (для backward compat — кто ещё юзает напрямую)."""
        from app.services.tonapi_pool import next_key
        key = next_key() or (getattr(self.settings, "ton_api_key", "") or "")
        return {"Authorization": f"Bearer {key}"} if key else {}

    async def _tonapi_get_json(
        self, url: str, *, params: dict | None = None, timeout: float = 15.0,
    ) -> dict | list | None:
        """
        GET к TonAPI с авторотацией ключей и обработкой 429.
          • До 3 попыток.
          • На каждой попытке next_key() из пула.
          • 429 → mark_429(key) → следующий ключ.
          • Любой другой HTTPError → return None.
        Возвращает распарсенный JSON либо None.
        """
        import logging as _logging
        _log = _logging.getLogger(__name__)
        from app.services.tonapi_pool import next_key, mark_429
        import asyncio as _aio
        for attempt in range(3):
            key = next_key()
            if not key:
                key = getattr(self.settings, "ton_api_key", "") or ""
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            key_tag = (key[:8] + "…" if key else "<none>")
            # Fast-fail: пул пуст (все ключи в cooldown) и .env ключа нет —
            # анонимный запрос почти гарантированно словит 429 от TonAPI
            # (на public IP ещё более жёсткий лимит). Тратить 3 попытки +
            # sleep между ними бессмысленно — возвращаем None сразу.
            if not key:
                _log.info(
                    "tonapi skip (no key in pool): url=%s",
                    url.split("?")[0],
                )
                return None
            try:
                r = await _shared_http().get(
                    url, params=params, headers=headers, timeout=timeout,
                )
                if r.status_code == 429:
                    _log.warning(
                        "tonapi 429: url=%s key=%s attempt=%d",
                        url.split("?")[0], key_tag, attempt,
                    )
                    if key:
                        mark_429(key)
                    await _aio.sleep(0.3 + attempt * 0.3)
                    continue
                if r.status_code >= 400:
                    _log.warning(
                        "tonapi %s: url=%s key=%s attempt=%d body=%r",
                        r.status_code, url.split("?")[0], key_tag, attempt,
                        (r.text or "")[:200],
                    )
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPError, ValueError) as exc:
                _log.warning(
                    "tonapi http err: url=%s key=%s attempt=%d err=%r",
                    url.split("?")[0], key_tag, attempt, exc,
                )
                if attempt < 2:
                    await _aio.sleep(0.3)
                    continue
                return None
        return None

    async def link_wallet(self, db: AsyncSession, user_id: int, wallet_address: str) -> Account:
        account = (
            await db.execute(
                select(Account).where(
                    and_(
                        Account.user_id == user_id,
                        Account.account_type == AccountType.TON_WALLET,
                        Account.external_ref == wallet_address,
                    )
                )
            )
        ).scalars().first()
        if not account:
            # Назначаем следующий по порядку sort_order и помечаем избранным,
            # если это первый кошелёк юзера. Так свежий импорт сразу становится
            # «главным», если других нет.
            from sqlalchemy import func as _func
            max_order = (
                await db.execute(
                    select(_func.coalesce(_func.max(Account.sort_order), 0)).where(
                        Account.user_id == user_id,
                        Account.account_type == AccountType.TON_WALLET,
                    )
                )
            ).scalar_one()
            has_any = (
                await db.execute(
                    select(Account.id).where(
                        Account.user_id == user_id,
                        Account.account_type == AccountType.TON_WALLET,
                        Account.is_active.is_(True),
                    ).limit(1)
                )
            ).scalar_one_or_none()
            account = Account(
                user_id=user_id,
                account_type=AccountType.TON_WALLET,
                display_name="TON wallet",
                external_ref=wallet_address,
                sort_order=int(max_order or 0) + 1,
                is_favorite=not has_any,
            )
            db.add(account)
        account.is_active = True
        # Если кошелёк создан/реактивирован внутри топика — биндим его
        # сюда ТОЛЬКО когда привязки нет. Если уже привязан к другому
        # топику — НЕ перебиваем, иначе кошельки начнут расползаться
        # между темами и уведомления уходить не туда. Защита от дубля
        # должна быть на вызывающей стороне (см. handlers/topics.py).
        try:
            from app.bot.panel import get_current_thread_id
            tid = get_current_thread_id()
            if tid and not account.topic_id:
                account.topic_id = tid
        except Exception:
            pass
        await db.commit()
        await db.refresh(account)
        return account

    async def unlink_wallet(self, db: AsyncSession, user_id: int, wallet_address: str) -> None:
        account = (
            await db.execute(
                select(Account).where(
                    Account.user_id == user_id,
                    Account.account_type == AccountType.TON_WALLET,
                    Account.external_ref == wallet_address,
                )
            )
        ).scalars().first()
        if account:
            account.is_active = False
            await db.commit()

    async def get_active_account(self, db: AsyncSession, user_id: int) -> Account | None:
        return (
            await db.execute(
                select(Account).where(
                    Account.user_id == user_id,
                    Account.account_type == AccountType.TON_WALLET,
                    Account.is_active.is_(True),
                )
            )
        ).scalars().first()

    async def has_new_activity(self, account: Account) -> bool:
        """Лёгкая проверка БЕЗ DB-сессии: изменился ли last_lt кошелька с
        прошлого тика. Используется scheduler'ом, чтобы НЕ открывать DB-сессию
        (и не занимать коннект пула) для ~95% кошельков, где ничего не пришло.

        True  → есть новая активность (или дёшево проверить не вышло) — нужен
                полный sync_transactions.
        False → активности нет, кошелёк можно пропустить.

        ВАЖНО: при сбое liteserver (current_lt=None) возвращаем True, чтобы не
        потерять депозит — полный путь сходит в TonAPI как и раньше.
        """
        try:
            current_lt = await _lite_get_last_lt(account.external_ref)
        except Exception:
            current_lt = None
        if current_lt is None:
            return True
        cached_lt = _last_seen_lt.get(account.id)
        return cached_lt is None or current_lt > cached_lt

    async def sync_transactions(self, db: AsyncSession, account: Account) -> int:
        """
        Парсит /accounts/{addr}/events tonapi и записывает новые TonTransfer
        и JettonTransfer (USDT/USDC/…) в transactions. Возвращает количество
        вставленных строк. Новые income-строки сохраняются с notified=False
        — их подхватит фоновый воркер уведомлений.
        """
        inserted_objs = await self._sync_via_events(db, account)
        await db.commit()
        return len(inserted_objs)

    async def _sync_via_events(
        self, db: AsyncSession, account: Account,
    ) -> list[Transaction]:
        from app.services.tonapi_pool import next_key, mark_429
        addr = account.external_ref

        # Phase D (hybrid): сначала проверяем через liteserver last_trans_lt.
        # Если он не изменился с прошлого тика — на счёте нет новой активности,
        # TonAPI не дёргаем вообще. Это режет ~95% TonAPI-вызовов scheduler'а
        # (когда юзеры просто сидят и ничего не приходит).
        try:
            current_lt = await _lite_get_last_lt(addr)
        except Exception:
            current_lt = None
        if current_lt is not None:
            cached_lt = _last_seen_lt.get(account.id)
            if cached_lt is not None and current_lt <= cached_lt:
                # Ничего нового — рано выходим.
                return []
            # Запомним только ПОСЛЕ успешного TonAPI-фетча, чтобы при
            # частичном фейле повторили попытку на следующем тике.

        url = f"{self.settings.ton_api_url}/accounts/{addr}/events"
        events = []
        fetch_succeeded = False
        for attempt in range(3):
            key_used = next_key()
            headers = {"Authorization": f"Bearer {key_used}"} if key_used else {}
            try:
                response = await _shared_http().get(
                    url, params={"limit": 50}, headers=headers, timeout=20,
                )
                if response.status_code == 429 and key_used:
                    mark_429(key_used)
                    # Если есть ещё ключи — попробуем следующий сразу.
                    continue
                response.raise_for_status()
                events = response.json().get("events", []) or []
                fetch_succeeded = True
                break
            except (httpx.HTTPError, ValueError):
                if attempt < 2:
                    continue
                return []

        # Обновляем lt-кеш только при успешном фетче. Если TonAPI вернул 429
        # на все 3 попытки — оставляем старый lt чтобы попытка повторилась
        # на следующем тике scheduler'а.
        if fetch_succeeded and current_lt is not None:
            _last_seen_lt[account.id] = current_lt
        # Если в events есть жетонные операции (получение/отправка) —
        # инвалидируем 12-часовой кеш чтобы следующий рендер увидел
        # актуальный баланс. На pure-TON-переводах кеш ЖЕТОНОВ не трогаем
        # (TON-баланс читается с liteserver, всегда свежий).
        if events:
            has_jetton_activity = any(
                (action.get("type") == "JettonTransfer")
                for event in events
                for action in (event.get("actions") or [])
            )
            if has_jetton_activity:
                _JETTONS_DETAILED_CACHE.pop(addr, None)

        owner_addrs = {self._normalize(addr)}
        fee_wallet_hex = self._normalize(_FEE_WALLET_ADDR)
        # Адрес спонсорского кошелька (докидка газа). Входящие TON с него —
        # служебные, в историю/уведомления не идут.
        _gas_sponsor_addr = (getattr(self.settings, "gas_sponsor_address", "") or "").strip()
        gas_sponsor_hex = self._normalize(_gas_sponsor_addr) if _gas_sponsor_addr else ""
        inserted: list[Transaction] = []
        for event in events:
            event_id = event.get("event_id")
            if not event_id:
                continue
            actions = event.get("actions") or []
            timestamp = event.get("timestamp")
            for ai, action in enumerate(actions):
                # Уникальный external_tx_id: event_id + индекс action,
                # т.к. одно событие может содержать несколько переводов.
                ext_id = f"{event_id}#{ai}"
                # .scalars().first() вместо scalar_one_or_none — в БД мог
                # остаться дубль того же external_tx_id из старой гонки
                # параллельного sync; нам важно лишь «существует ли хотя
                # бы одна», а MultipleResultsFound валил весь sync кошелька.
                exists = (
                    await db.execute(
                        select(Transaction.id)
                        .where(Transaction.external_tx_id == ext_id)
                        .limit(1)
                    )
                ).scalars().first()
                if exists:
                    continue
                parsed = self._parse_action(action, owner_addrs)
                if parsed is None:
                    continue
                amount = parsed["amount"]
                currency = parsed["currency"]
                direction = parsed["direction"]
                description = parsed["description"]
                created_at = (
                    datetime.utcfromtimestamp(timestamp)
                    if isinstance(timestamp, int) else datetime.utcnow()
                )

                recipient_hex = self._recipient_hex(action)

                # Докидка газа со спонсорского кошелька — служебный поток (бот
                # сам докидывает TON на сетевую комиссию, юзер их не «получал» —
                # они тут же сгорают на газ). В историю НЕ пишем и НЕ уведомляем:
                # вставляем нулевой скрытый маркер (notified=True), чтобы ре-синк
                # не пытался вставить эту action заново.
                if (
                    direction == TransactionType.INCOME
                    and currency == Currency.TON
                    and gas_sponsor_hex
                    and self._sender_hex(action) == gas_sponsor_hex
                ):
                    cat_fee = await get_or_create_category(db, "crypto_fee_merged")
                    db.add(Transaction(
                        user_id=account.user_id, account_id=account.id,
                        tx_type=direction, amount=Decimal("0"), currency=currency,
                        category="crypto_fee_merged",
                        category_id=cat_fee.id if cat_fee else None,
                        description="gas-sponsor topup (hidden)", external_tx_id=ext_id,
                        created_at=created_at, notified=True,
                    ))
                    continue

                # Swap-комиссия (memo 'swap-fee') — служебная, в историю НЕ
                # пишем вообще. Маркер с notified=True, чтобы ре-синк не
                # вставил её заново.
                if (
                    direction == TransactionType.EXPENSE
                    and (description or "").strip() == "swap-fee"
                ):
                    cat_fee = await get_or_create_category(db, "crypto_fee_merged")
                    db.add(Transaction(
                        user_id=account.user_id, account_id=account.id,
                        tx_type=direction, amount=Decimal("0"), currency=currency,
                        category="crypto_fee_merged",
                        category_id=cat_fee.id if cat_fee else None,
                        description="swap-fee (hidden)", external_tx_id=ext_id,
                        created_at=created_at, notified=True,
                    ))
                    continue

                # EXPENSE → наш FEE_WALLET: в историю как отдельную строку
                # не пишем. Если в последнюю минуту по этому же кошельку и
                # валюте уже есть EXPENSE — приплюсовываем сумму к нему,
                # чтобы юзер видел один итоговый расход.
                if (
                    direction == TransactionType.EXPENSE
                    and recipient_hex == fee_wallet_hex
                ):
                    from datetime import timedelta as _td
                    sibling = (
                        await db.execute(
                            select(Transaction).where(
                                and_(
                                    Transaction.account_id == account.id,
                                    Transaction.tx_type == TransactionType.EXPENSE,
                                    Transaction.currency == currency,
                                    Transaction.created_at >= created_at - _td(minutes=2),
                                )
                            ).order_by(Transaction.created_at.desc()).limit(1)
                        )
                    ).scalars().first()
                    if sibling is not None:
                        sibling.amount = Decimal(sibling.amount or 0) + amount
                        # Помечаем external_tx_id, чтобы повторный sync не
                        # попытался вставить эту action заново.
                        # Дублируем его в description как маркер, а сам
                        # external_tx_id оставляем уникальным под этот action.
                        cat_merged = await get_or_create_category(db, "crypto_fee_merged")
                        merged_marker = Transaction(
                            user_id=account.user_id,
                            account_id=account.id,
                            tx_type=direction,
                            amount=Decimal("0"),
                            currency=currency,
                            category="crypto_fee_merged",
                            category_id=cat_merged.id if cat_merged else None,
                            description=f"merged into tx {sibling.id}",
                            external_tx_id=ext_id,
                            created_at=created_at,
                            notified=True,
                        )
                        db.add(merged_marker)
                        continue
                    # Если sibling не нашли (комиссия пришла раньше основной
                    # отправки или сама по себе) — записываем обычной строкой.

                recipient_friendly = self._recipient_friendly(action)
                # FK lookups для нормализованной схемы. Идут до создания tx,
                # потому что нам нужны id. flush() внутри даёт id без commit().
                cat_crypto = await get_or_create_category(db, "crypto")
                jetton_obj = None
                if parsed.get("jetton_ticker"):
                    jetton_obj = await get_or_create_jetton(
                        db,
                        master_address=parsed.get("jetton_master"),
                        ticker=parsed["jetton_ticker"],
                        decimals=parsed.get("jetton_decimals", 9),
                    )
                addr_obj = None
                if direction == TransactionType.EXPENSE and recipient_friendly:
                    addr_obj = await get_or_create_address(db, recipient_friendly)
                tx = Transaction(
                    user_id=account.user_id,
                    account_id=account.id,
                    tx_type=direction,
                    amount=_clamp_tx_amount(amount),
                    currency=currency,
                    category="crypto",
                    category_id=cat_crypto.id if cat_crypto else None,
                    jetton_id=jetton_obj.id if jetton_obj else None,
                    recipient_address_id=addr_obj.id if addr_obj else None,
                    description=description,
                    external_tx_id=ext_id,
                    recipient_ref=(
                        recipient_friendly
                        if direction == TransactionType.EXPENSE else None
                    ),
                    created_at=created_at,
                    notified=(direction != TransactionType.INCOME),
                )
                db.add(tx)
                inserted.append(tx)
        return inserted

    @staticmethod
    def _recipient_friendly(action: dict) -> str:
        """Friendly UQ/EQ адрес получателя для сохранения в БД и показа юзеру."""
        atype = action.get("type")
        data = action.get(atype) or {}
        recipient = (data.get("recipient") or {}).get("address") or ""
        if not recipient:
            return ""
        try:
            from pytoniq_core.boc.address import Address
            # Bounceable=False даёт UQ-форму, более привычную пользователям.
            return Address(recipient.strip()).to_str(is_bounceable=False)
        except Exception:
            return recipient.strip()

    @staticmethod
    def _recipient_hex(action: dict) -> str:
        """Извлекает каноничный hex hash-part получателя из action."""
        atype = action.get("type")
        data = action.get(atype) or {}
        recipient = (data.get("recipient") or {}).get("address") or ""
        if not recipient:
            return ""
        try:
            from pytoniq_core.boc.address import Address
            return Address(recipient.strip()).hash_part.hex()
        except Exception:
            return recipient.strip().lower()

    @staticmethod
    def _sender_hex(action: dict) -> str:
        """Каноничный hex hash-part отправителя из action (для INCOME)."""
        atype = action.get("type")
        data = action.get(atype) or {}
        sender = (data.get("sender") or {}).get("address") or ""
        if not sender:
            return ""
        try:
            from pytoniq_core.boc.address import Address
            return Address(sender.strip()).hash_part.hex()
        except Exception:
            return sender.strip().lower()

    @staticmethod
    def _normalize(addr: str | None) -> str:
        """
        Канонизируем адрес в hex hash_part через pytoniq_core.Address.
        Это умеет парсить и raw ('0:hex…'), и friendly (UQ/EQ base64url) форму
        и приводит всё к одному хешу. Без этого сравнение чужого 'recipient'
        от tonapi (raw hex) с нашим external_ref (UQ-base64) НИКОГДА не
        совпадало → всё помечалось EXPENSE и уведомления не шли.
        """
        if not addr:
            return ""
        try:
            from pytoniq_core.boc.address import Address
            a = Address(addr.strip())
            # hash_part — bytes(32). Сравниваем по hex.
            return a.hash_part.hex()
        except Exception:
            return addr.strip().lower()

    def _parse_action(
        self, action: dict, owner_addrs: set[str],
    ) -> dict | None:
        """
        Возвращает dict с полями:
          amount, currency, direction, description,
          jetton_master (str|None), jetton_ticker (str|None), jetton_decimals (int)
        Жетонные поля проставляются только для JettonTransfer; для TonTransfer
        и нативных переводов — None.
        """
        atype = action.get("type")
        if atype == "TonTransfer":
            data = action.get("TonTransfer") or {}
            recipient = (data.get("recipient") or {}).get("address") or ""
            raw_amount = int(data.get("amount", 0) or 0)
            amount = Decimal(str(raw_amount)) / Decimal("1000000000")
            is_income = self._normalize(recipient) in owner_addrs
            return {
                "amount": amount,
                "currency": Currency.TON,
                "direction": TransactionType.INCOME if is_income else TransactionType.EXPENSE,
                "description": (data.get("comment") or "ton transfer")[:255],
                "jetton_master": None,
                "jetton_ticker": None,
                "jetton_decimals": 9,
            }
        if atype == "JettonTransfer":
            data = action.get("JettonTransfer") or {}
            jetton = data.get("jetton") or {}
            symbol = (jetton.get("symbol") or "").upper().replace("₮", "T")
            master_address = (jetton.get("address") or "") or None
            try:
                decimals = int(jetton.get("decimals", 9))
            except Exception:
                decimals = 9
            try:
                raw_amount = int(data.get("amount", 0) or 0)
            except Exception:
                raw_amount = 0
            amount = Decimal(str(raw_amount)) / Decimal(10 ** decimals)
            recipient = (data.get("recipient") or {}).get("address") or ""
            is_income = self._normalize(recipient) in owner_addrs
            try:
                currency = Currency(symbol)
                desc = (data.get("comment") or f"{symbol} transfer")[:255]
            except ValueError:
                # Неизвестный жетон → Currency.OTHER. Тикер раньше хранился
                # первым словом description; теперь — через jetton_id FK.
                # description оставляем только под комментарий юзера (либо
                # дефолт-маркер для обратной совместимости с legacy-чтением).
                currency = Currency.OTHER
                desc = (data.get("comment") or f"{symbol} transfer")[:255]
            return {
                "amount": amount,
                "currency": currency,
                "direction": TransactionType.INCOME if is_income else TransactionType.EXPENSE,
                "description": desc,
                "jetton_master": master_address,
                "jetton_ticker": symbol or None,
                "jetton_decimals": decimals,
            }
        return None

    async def get_live_balance_ton(self, account: Account) -> Decimal | None:
        # Phase B: пробуем liteserver сначала — он не упирается в TonAPI 1 RPS.
        # Если liteserver не отвечает (публичные иногда тупят), fallback на TonAPI.
        nano = await _lite_get_balance_nano(account.external_ref)
        if nano is not None:
            return Decimal(nano) / Decimal("1000000000")

        url = f"{self.settings.ton_api_url}/blockchain/accounts/{account.external_ref}"
        payload = await self._tonapi_get_json(url)
        if not isinstance(payload, dict):
            return None
        raw_balance = payload.get("balance")
        if raw_balance is None:
            return None
        return Decimal(str(raw_balance)) / Decimal("1000000000")

    async def get_jettons_detailed(
        self, account: Account, *, none_on_fail: bool = False,
    ) -> list[dict] | None:
        """
        Returns [{symbol, amount, usd_value}] for every jetton with positive balance.
        usd_value is None when API has no price for the token.

        Кеш 12 часов per wallet. Если TonAPI временно недоступен (429 /
        пул пуст) — отдаём stale-кеш вместо пустого списка, чтобы профиль
        не показывал «нет жетонов» когда они на самом деле есть.

        none_on_fail=True: при сбое API И отсутствии кеша возвращаем None
        (а не []), чтобы вызывающий мог отличить «сбой» от «реально нет
        жетонов» и не обнулить балансы (так профиль не теряет USDT при 429
        на холодном кеше).
        """
        import time as _time
        cache_key = account.external_ref
        cached = _JETTONS_DETAILED_CACHE.get(cache_key)
        now = _time.time()
        if cached and (now - cached[1]) < _JETTONS_DETAILED_TTL:
            return cached[0]

        # Phase B: основной источник — liteserver (whitelist USDT/USDC/NOT) +
        # цены DeDust (p2p_rate_service). TonAPI не дёргаем, если lite ответил.
        lite = await _lite_get_whitelist_balances(account.external_ref)
        if lite is not None:
            from app.services import p2p_rate_service
            results: list[dict] = []
            for sym, amt, dec, master in lite:
                if amt <= 0:
                    continue
                if sym.upper() in STABLECOIN_SYMBOLS:
                    unit: Decimal | None = Decimal("1")
                else:
                    unit = await p2p_rate_service.crypto_usd_price(sym)
                usd_value = (amt * unit) if unit is not None else None
                results.append({
                    "symbol": sym, "amount": amt, "usd_value": usd_value,
                    "master_address": master, "decimals": dec,
                })
            _JETTONS_DETAILED_CACHE[cache_key] = (results, now)
            return results

        # Fallback: liteserver не ответил → старый путь через TonAPI (enriched).
        url = f"{self.settings.ton_api_url}/accounts/{account.external_ref}/jettons"
        payload = await self._tonapi_get_json(url, params={"currencies": "usd"})
        if not isinstance(payload, dict):
            # TonAPI не ответил — если был кеш (даже stale), лучше показать
            # старые балансы чем пустой профиль. cache_at не обновляем,
            # чтобы следующий рендер всё ещё попытался освежить.
            if cached is not None:
                return cached[0]
            return None if none_on_fail else []
        balances = payload.get("balances", []) or []

        results: list[dict] = []
        for entry in balances:
            jetton = entry.get("jetton", {}) or {}
            symbol = jetton.get("symbol", "")
            decimals = int(jetton.get("decimals", 9))
            master_address = jetton.get("address", "") or ""
            try:
                amount = Decimal(str(entry.get("balance", "0"))) / Decimal(10 ** decimals)
            except Exception:
                continue
            if amount <= 0:
                continue
            usd_value: Decimal | None = None
            if symbol.upper() in STABLECOIN_SYMBOLS or symbol == "USD₮":
                usd_value = amount
            else:
                price_info = entry.get("price") or {}
                prices = (price_info.get("prices") or {}) if isinstance(price_info, dict) else {}
                usd_price = prices.get("USD") or prices.get("usd")
                if usd_price:
                    try:
                        usd_value = amount * Decimal(str(usd_price))
                    except Exception:
                        usd_value = None
            results.append({
                "symbol": symbol, "amount": amount, "usd_value": usd_value,
                "master_address": master_address, "decimals": decimals,
            })
        _JETTONS_DETAILED_CACHE[cache_key] = (results, now)
        return results

    async def get_stable_balances_lite(self, account: Account) -> dict[str, Decimal] | None:
        """
        Балансы стейблов (USDT/USDC) через liteserver — НЕ зависит от TonAPI
        rate-limit'а. Возвращает {symbol: amount} (только положительные) или
        None, если liteserver не ответил. Используется wallet-view как
        надёжный источник USDT, когда TonAPI 429-ит и get_jettons_detailed пуст.
        """
        items = await _lite_get_stable_balances(account.external_ref)
        if items is None:
            return None
        return {sym: amt for sym, amt in items}

    async def get_jetton_balances_usd(self, account: Account) -> tuple[list[tuple[str, Decimal]], Decimal]:
        """
        Returns ([(symbol, amount), ...], total_usd) for jetton balances.
        Stablecoins counted 1:1 USD; other tokens skipped.

        Phase C: пробуем liteserver whitelist (USDT/USDC) первым — там
        нет TonAPI rate-limit'а. Если хоть один lite-запрос упал —
        полный fallback на TonAPI как раньше.
        """
        lite_items = await _lite_get_stable_balances(account.external_ref)
        if lite_items is not None:
            # Фильтр и подсчёт total_usd как раньше (1:1 для стейблов).
            items: list[tuple[str, Decimal]] = []
            total_usd = Decimal("0")
            for sym, amt in lite_items:
                if amt < Decimal("0.01"):
                    continue
                items.append((sym, amt))
                total_usd += amt
            return items, total_usd

        # TonAPI fallback (полный whitelist STABLECOIN_SYMBOLS).
        url = f"{self.settings.ton_api_url}/accounts/{account.external_ref}/jettons"
        try:
            response = await _shared_http().get(
                url, headers=self._tonapi_headers(), timeout=15,
            )
            if response.status_code != 200:
                return [], Decimal("0")
            balances = response.json().get("balances", [])
        except (httpx.HTTPError, ValueError):
            return [], Decimal("0")

        items = []
        total_usd = Decimal("0")
        for entry in balances:
            raw = entry.get("balance", "0")
            jetton = entry.get("jetton", {})
            symbol = jetton.get("symbol", "")
            decimals = int(jetton.get("decimals", 9))
            amount = Decimal(str(raw)) / Decimal(10 ** decimals)
            if amount < Decimal("0.01"):
                continue
            if symbol.upper() in STABLECOIN_SYMBOLS or symbol == "USD₮":
                items.append((symbol, amount))
                total_usd += amount
        return items, total_usd

    async def ton_price_usd(self) -> Decimal | None:
        """TON/USD spot price.

        Многоуровневый источник + кэш на 5 минут:
          1. Свежий кэш (<5 мин) — отдаём сразу.
          2. CoinGecko (бесплатный, может прилечь от 429).
          3. Binance ticker (TONUSDT).
          4. Stale кэш (>5 мин) — лучше старая цена чем None.
        """
        import time as _t
        now = _t.time()
        cached = _TON_PRICE_CACHE.get("value")
        cached_ts = _TON_PRICE_CACHE.get("ts", 0)
        if cached and (now - cached_ts) < 300:
            return cached

        # Coingecko.
        try:
            r = await _shared_http().get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={"ids": "the-open-network", "vs_currencies": "usd"},
                timeout=8,
            )
            r.raise_for_status()
            usd = r.json().get("the-open-network", {}).get("usd")
            if usd is not None:
                price = Decimal(str(usd))
                _TON_PRICE_CACHE["value"] = price
                _TON_PRICE_CACHE["ts"] = now
                return price
        except (httpx.HTTPError, ValueError, KeyError):
            pass

        # Binance fallback.
        try:
            r = await _shared_http().get(
                "https://api.binance.com/api/v3/ticker/price",
                params={"symbol": "TONUSDT"},
                timeout=8,
            )
            r.raise_for_status()
            p = r.json().get("price")
            if p is not None:
                price = Decimal(str(p))
                _TON_PRICE_CACHE["value"] = price
                _TON_PRICE_CACHE["ts"] = now
                return price
        except (httpx.HTTPError, ValueError, KeyError):
            pass

        # Better stale price than nothing.
        return cached
