import asyncio
import contextlib
import logging
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncConnection

from app.bot.main import create_bot, create_dispatcher
from app.db.base import Base
from app.db.session import engine
from app.workers.scheduler import create_scheduler

# Initialise logging once at process start. Without this, root logger stays
# at WARNING and all log.info(...) calls (including wallet-derive diagnostics)
# silently disappear from journalctl.
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Silence the noisiest libs so wallet diagnostics aren't drowned out.
for noisy in ("httpx", "httpcore", "aiogram.event", "apscheduler"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


# Lightweight in-place migrations for additive changes (new columns) so that
# existing SQLite databases stay compatible without a full Alembic migration.
# Each entry: (table_name, column_name, sql_type_with_default).
_PENDING_COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("users", "language", "VARCHAR(8) DEFAULT 'ru'"),
    ("accounts", "is_favorite", "BOOLEAN DEFAULT 0"),
    ("accounts", "sort_order", "INTEGER DEFAULT 0"),
    ("transactions", "notified", "BOOLEAN DEFAULT 1"),  # 1: don't spam users for legacy rows
    ("users", "fee_payment_mode", "VARCHAR(16) DEFAULT 'same'"),
    ("accounts", "topic_id", "INTEGER"),
    ("orphaned_topics", "previous_icon_emoji_id", "VARCHAR(64) DEFAULT ''"),
    ("transactions", "recipient_ref", "VARCHAR(128)"),
    ("cheques", "creator_topic_id", "INTEGER"),
    ("cheques", "media_type", "VARCHAR(16) DEFAULT NULL"),
    # Фаза 1 нормализации: FK на справочники. FK constraint не пишем тут,
    # SQLite не enforce'ит inline-FK у ADD COLUMN; ORM-relationship использует
    # их сам через select.
    ("transactions", "jetton_id", "INTEGER"),
    ("transactions", "recipient_address_id", "INTEGER"),
    ("transactions", "category_id", "INTEGER"),
    ("cheques", "inline_message_id", "VARCHAR(128)"),
    # Referral system
    ("users", "referral_code", "VARCHAR(16)"),
    ("users", "referred_by_user_id", "INTEGER"),
    ("users", "referral_pending_usd", "NUMERIC(14,4) DEFAULT 0"),
    ("users", "referral_paid_usd", "NUMERIC(14,4) DEFAULT 0"),
    ("users", "referral_notify", "BOOLEAN DEFAULT 1"),
    # Чек: слать ли в сообщение о неподписке ссылку на канал.
    ("cheques", "sub_send_link", "BOOLEAN DEFAULT 1"),
    # Счёт: фикс-сумма к оплате (инлайн-счета). NULL — сумма произвольная.
    ("invoices", "fixed_amount", "NUMERIC(28,9)"),
    # Подписки: стадия отправленных напоминаний об истечении (0/1/2).
    ("subscriptions", "reminder_stage", "INTEGER DEFAULT 0"),
    # P2P тихие часы: окно (минуты от полуночи в локальном tz), когда объявления скрыты.
    ("p2p_profiles", "quiet_from", "INTEGER"),
    ("p2p_profiles", "quiet_to", "INTEGER"),
    # P2P: инициатор потребовал обязательное подтверждение оплаты.
    ("p2p_trades", "require_proof", "BOOLEAN DEFAULT 0"),
    # P2P смарт-контракт-эскроу: адрес пер-сделочного контракта + хеши операций.
    ("p2p_trades", "escrow_address", "VARCHAR(80)"),
    ("p2p_trades", "lock_tx", "VARCHAR(80)"),
    ("p2p_trades", "release_tx", "VARCHAR(80)"),
    # Мультичейн: сеть кошелька (ton|evm), default ton для существующих.
    ("accounts", "chain", "VARCHAR(16) DEFAULT 'ton'"),
]


async def _ensure_new_columns_pg(conn: AsyncConnection) -> None:
    """Postgres-путь для новых колонок: create_all не ALTER'ит существующие
    таблицы, поэтому добавляем колонки вручную. Идемпотентно через
    ADD COLUMN IF NOT EXISTS."""
    for table, column, ddl in (
        ("p2p_profiles", "quiet_from", "INTEGER"),
        ("p2p_profiles", "quiet_to", "INTEGER"),
        ("p2p_trades", "require_proof", "BOOLEAN DEFAULT FALSE"),
        ("p2p_trades", "escrow_address", "VARCHAR(80)"),
        ("p2p_trades", "lock_tx", "VARCHAR(80)"),
        ("p2p_trades", "release_tx", "VARCHAR(80)"),
        ("accounts", "chain", "VARCHAR(16) DEFAULT 'ton'"),
    ):
        try:
            await conn.execute(text(
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}"
            ))
        except Exception:
            pass


async def _ensure_columns(conn: AsyncConnection) -> None:
    for table, column, ddl in _PENDING_COLUMN_MIGRATIONS:
        existing = (await conn.execute(text(f"PRAGMA table_info({table})"))).fetchall()
        cols = {row[1] for row in existing}
        if column in cols:
            continue
        try:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
        except Exception:
            pass


async def _ensure_indexes(conn: AsyncConnection) -> None:
    """Create composite indexes that create_all won't add to already-existing
    tables. Portable `CREATE INDEX IF NOT EXISTS` works on both SQLite and PG."""
    for ddl in (
        "CREATE INDEX IF NOT EXISTS ix_transactions_user_created "
        "ON transactions (user_id, created_at)",
    ):
        try:
            await conn.execute(text(ddl))
        except Exception:
            pass


async def _run_one_time_refresh(conn: AsyncConnection) -> None:
    """
    One-time chart-cache wipe + transaction recategorization.
    Idempotent: marker file & data-driven check make repeat runs no-ops.
    """
    import glob
    import os
    from pathlib import Path

    reports_dir = Path("reports")
    marker = reports_dir / ".style-v2-applied"

    # 1. Force regen of all cached chart images once.
    if reports_dir.exists() and not marker.exists():
        for pattern in ("pie_*.png", "user_*.png", "fx_*.png"):
            for f in glob.glob(str(reports_dir / pattern)):
                try:
                    os.remove(f)
                except Exception:
                    pass
        try:
            marker.touch()
        except Exception:
            pass

    # Рекатегоризация старых банковских транзакций больше не нужна — банковские
    # интеграции удалены, новые транзы пишутся с осмысленной категорией
    # (см. ton_service: category="crypto" + FK category_id).
    return


async def _backfill_wallet_ordering(conn: AsyncConnection) -> None:
    """
    Для уже существующих TON-кошельков выставляем sort_order по created_at
    (1..N в порядке создания) и помечаем самый старый is_favorite=1. Идемпотентно
    — пропускаем юзеров, у кого хотя бы один кошелёк уже размечен (sort_order>0
    или is_favorite=1).
    """
    try:
        users = (await conn.execute(text(
            "SELECT DISTINCT user_id FROM accounts WHERE account_type = 'TON_WALLET'"
        ))).fetchall()
    except Exception:
        return
    for (user_id,) in users:
        already = (await conn.execute(text(
            "SELECT 1 FROM accounts WHERE user_id = :u AND account_type = 'TON_WALLET' "
            "AND (is_favorite = true OR sort_order > 0) LIMIT 1"
        ), {"u": user_id})).first()
        if already:
            continue
        rows = (await conn.execute(text(
            "SELECT id FROM accounts WHERE user_id = :u AND account_type = 'TON_WALLET' "
            "ORDER BY created_at ASC, id ASC"
        ), {"u": user_id})).fetchall()
        for idx, (acc_id,) in enumerate(rows, start=1):
            try:
                await conn.execute(text(
                    "UPDATE accounts SET sort_order = :s WHERE id = :i"
                ), {"s": idx, "i": acc_id})
            except Exception:
                pass
        if rows:
            try:
                await conn.execute(text(
                    "UPDATE accounts SET is_favorite = true WHERE id = :i"
                ), {"i": rows[0][0]})
            except Exception:
                pass


async def _dedupe_topic_bindings(conn: AsyncConnection) -> None:
    """
    Чинит ситуацию когда из-за прошлого бага один и тот же topic_id
    оказался прицеплен к нескольким аккаунтам. Оставляем самый ранний
    по id, остальным обнуляем topic_id (становятся «глобальными»).
    Идемпотентно.
    """
    try:
        dupes = (await conn.execute(text(
            "SELECT user_id, topic_id, MIN(id) AS keep_id, COUNT(*) AS cnt "
            "FROM accounts "
            "WHERE account_type = 'TON_WALLET' AND topic_id IS NOT NULL "
            "GROUP BY user_id, topic_id HAVING COUNT(*) > 1"
        ))).fetchall()
    except Exception:
        return
    for row in dupes:
        try:
            await conn.execute(text(
                "UPDATE accounts SET topic_id = NULL "
                "WHERE user_id = :u AND topic_id = :t AND id != :keep"
            ), {"u": row.user_id, "t": row.topic_id, "keep": row.keep_id})
        except Exception:
            pass


async def _drop_currency_check_constraints(conn: AsyncConnection) -> None:
    """
    Удаляем устаревшие CHECK-constraint на колонке currency: они генерились
    SQLAlchemy с фиксированным списком валют и блокировали новые жетоны
    (NOT, DOGS, HMSTR, …) на уровне INSERT. SQLite не умеет ALTER CONSTRAINT,
    поэтому пишем через writable_schema. Идемпотентно: если CHECK уже нет —
    REPLACE ничего не делает.
    """
    try:
        for tbl in ("transactions", "users", "daily_rate_snapshots"):
            row = (await conn.execute(text(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=:n"
            ), {"n": tbl})).first()
            if not row or not row[0] or "CHECK" not in row[0].upper():
                continue
            await conn.execute(text("PRAGMA writable_schema = 1"))
            import re as _re
            new_sql = _re.sub(
                r",?\s*CHECK\s*\(\s*\w+\s+IN\s*\([^)]*\)\s*\)",
                "",
                row[0],
                flags=_re.IGNORECASE,
            )
            await conn.execute(text(
                "UPDATE sqlite_master SET sql = :sql "
                "WHERE type='table' AND name = :n"
            ), {"sql": new_sql, "n": tbl})
            await conn.execute(text("PRAGMA writable_schema = 0"))
    except Exception:
        pass


async def _backfill_lookup_tables(conn: AsyncConnection) -> None:
    """
    Фаза 1 нормализации: переносим уникальные значения category / recipient_ref /
    OTHER-ticker (первое слово description) в справочники и проставляем FK на
    `transactions`. Идемпотентно: SQL-условия `IS NULL` пропускают уже
    мигрированные строки. Старые колонки category/recipient_ref/description
    остаются как есть до фазы 4 (Postgres) — это даёт безопасный откат.
    """
    # Быстрый exit: если все строки с непустыми старыми колонками уже имеют FK,
    # ничего делать не надо.
    pending = (await conn.execute(text(
        "SELECT 1 FROM transactions "
        "WHERE (category_id IS NULL AND category IS NOT NULL AND category != '') "
        "   OR (recipient_address_id IS NULL AND recipient_ref IS NOT NULL AND recipient_ref != '') "
        "   OR (jetton_id IS NULL AND currency = 'OTHER' "
        "        AND description IS NOT NULL AND instr(description, ' ') > 1) "
        "LIMIT 1"
    ))).first()
    if not pending:
        return

    # 1) Категории
    await conn.execute(text(
        "INSERT OR IGNORE INTO categories (name) "
        "SELECT DISTINCT category FROM transactions "
        "WHERE category IS NOT NULL AND category != ''"
    ))
    await conn.execute(text(
        "UPDATE transactions SET category_id = ("
        "  SELECT id FROM categories WHERE categories.name = transactions.category"
        ") WHERE category_id IS NULL AND category IS NOT NULL AND category != ''"
    ))

    # 2) Адреса получателей
    await conn.execute(text(
        "INSERT OR IGNORE INTO addresses (address) "
        "SELECT DISTINCT recipient_ref FROM transactions "
        "WHERE recipient_ref IS NOT NULL AND recipient_ref != ''"
    ))
    await conn.execute(text(
        "UPDATE transactions SET recipient_address_id = ("
        "  SELECT id FROM addresses WHERE addresses.address = transactions.recipient_ref"
        ") WHERE recipient_address_id IS NULL "
        "  AND recipient_ref IS NOT NULL AND recipient_ref != ''"
    ))

    # 3) Жетоны (только Currency.OTHER — тикер был первым словом description).
    # master_address у legacy строк нет — пишем NULL, lookup в нашем коде по
    # ticker когда master is NULL. Будущие записи через ton_service будут с
    # master_address из API.
    await conn.execute(text(
        "INSERT OR IGNORE INTO jettons (master_address, ticker, decimals) "
        "SELECT NULL, "
        "  UPPER(substr(description, 1, instr(description, ' ') - 1)), 9 "
        "FROM transactions "
        "WHERE currency = 'OTHER' AND description IS NOT NULL "
        "  AND instr(description, ' ') > 1 "
        "GROUP BY UPPER(substr(description, 1, instr(description, ' ') - 1))"
    ))
    await conn.execute(text(
        "UPDATE transactions SET jetton_id = ("
        "  SELECT id FROM jettons "
        "  WHERE jettons.master_address IS NULL "
        "    AND jettons.ticker = UPPER(substr(transactions.description, 1, "
        "                                       instr(transactions.description, ' ') - 1))"
        ") "
        "WHERE jetton_id IS NULL AND currency = 'OTHER' "
        "  AND description IS NOT NULL AND instr(description, ' ') > 1"
    ))


async def _dedup_snapshot_tables(conn: AsyncConnection) -> None:
    """
    Фаза 2: сворачиваем существующие дубли в snapshot-таблицах. Раньше
    `BalanceSnapshot` писался при каждом синке кошелька (раз в N секунд) —
    тысячи строк/сутки на аккаунт. После писатели UPSERT'ят в день, прун-job
    режет старые. Этот шаг — разово свернуть исторический мусор.

    Стратегия: для каждой группы (entity, день) оставляем строку с MAX(id) и
    удаляем остальные. Идемпотентно: на чистых данных DELETE удалит 0 строк.
    """
    groups = [
        ("balance_snapshots", "account_id", "snapshot_at"),
        ("profile_snapshots", "user_id", "snapshot_at"),
        ("daily_rate_snapshots", "ccy_code", "snapshot_at"),
    ]
    for table, entity_col, date_col in groups:
        try:
            await conn.execute(text(
                f"DELETE FROM {table} WHERE id NOT IN ("
                f"  SELECT MAX(id) FROM {table} "
                f"  GROUP BY {entity_col}, DATE({date_col})"
                f")"
            ))
        except Exception:
            pass

    # fx_rates — оставляем строго одну строку на (base, quote) с MAX(id).
    try:
        await conn.execute(text(
            "DELETE FROM fx_rates WHERE id NOT IN ("
            "  SELECT MAX(id) FROM fx_rates "
            "  GROUP BY base_currency, quote_currency"
            ")"
        ))
    except Exception:
        pass


async def _vacuum_after_phase2() -> None:
    """
    Фаза 3 housekeeping: разово включаем auto_vacuum=INCREMENTAL и делаем
    VACUUM чтобы освободить «дыры», оставшиеся от удалений фаз 1+2.

    VACUUM нельзя запускать внутри транзакции — поэтому создаём ОТДЕЛЬНЫЙ
    engine с `isolation_level="AUTOCOMMIT"` на уровне фабрики, а не накручиваем
    options на существующий коннект (прошлая версия с
    `await conn.execution_options(...)` падала, оставляя auto_vacuum=0).
    Маркер на диске делает шаг разовым.
    """
    from pathlib import Path
    from sqlalchemy.ext.asyncio import create_async_engine as _create_eng
    from app.config import get_settings as _gs

    marker = Path("reports/.vacuum-phase3-applied")
    if marker.exists():
        return
    eng = None
    try:
        eng = _create_eng(_gs().database_url, isolation_level="AUTOCOMMIT")
        async with eng.connect() as conn:
            await conn.execute(text("PRAGMA auto_vacuum = INCREMENTAL"))
            await conn.execute(text("VACUUM"))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except Exception as exc:
        import logging as _lg
        _lg.getLogger(__name__).warning("phase 3 VACUUM failed: %s", exc)
    finally:
        if eng is not None:
            await eng.dispose()


async def init_db(db_engine: AsyncEngine) -> None:
    # Под Postgres большинство фаз-миграций неприменимы:
    # • PRAGMA / sqlite_master / writable_schema — sqlite-only;
    # • VACUUM — pg делает сам через autovacuum;
    # • backfill уже отыграл на sqlite до миграции данных в pg;
    # • _ensure_columns добавляет колонки которые pg-create_all уже создаст.
    # Поэтому при pg запускаем только create_all + лёгкие, переносимые
    # выравнивания (sort_order, dedupe topic), которые остаются полезными.
    is_sqlite = db_engine.url.get_backend_name() == "sqlite"
    async with db_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if is_sqlite:
            await _ensure_columns(conn)
            await _drop_currency_check_constraints(conn)
        else:
            await _ensure_new_columns_pg(conn)
        await _ensure_indexes(conn)
        await _backfill_wallet_ordering(conn)
        await _dedupe_topic_bindings(conn)
        if is_sqlite:
            await _run_one_time_refresh(conn)
            await _backfill_lookup_tables(conn)
            await _dedup_snapshot_tables(conn)
    # VACUUM строго после коммита транзакции выше. SQLite-only.
    if is_sqlite:
        await _vacuum_after_phase2()


async def run_bot() -> None:
    # Sentry (опц.) — только если задан SENTRY_DSN и установлен sentry_sdk.
    from app.config import get_settings as _gs_sentry
    _dsn = (_gs_sentry().sentry_dsn or "").strip()
    if _dsn:
        try:
            import sentry_sdk
            sentry_sdk.init(dsn=_dsn, traces_sample_rate=0.0, send_default_pii=False)
        except Exception:
            pass
    await init_db(engine)
    bot = create_bot()
    dispatcher = create_dispatcher()
    scheduler = create_scheduler(bot=bot)
    scheduler.start()
    # Pre-warm LiteBalancer singleton в фоне. Cold-start LiteBalancer ~1.5с —
    # без прогрева первое чтение баланса после рестарта получит этот хит и
    # юзер видит «балик грузится».
    async def _prewarm():
        try:
            from app.services.ton_service import _get_lite_balancer
            await _get_lite_balancer()
        except Exception:
            pass
    asyncio.create_task(_prewarm())
    # Realtime-детект депозитов через TonAPI SSE (мгновенно vs ~5с поллера).
    # Поллер scheduler'а остаётся как fallback. Задача само-перезапускается;
    # на shutdown отменяем.
    from app.workers.ton_stream import run_account_stream
    stream_task = asyncio.create_task(run_account_stream(bot))

    from app.config import get_settings as _gs
    _s = _gs()
    try:
        if _s.use_webhook and _s.webhook_base_url:
            await _run_webhook(bot, dispatcher, _s)
        else:
            await dispatcher.start_polling(bot)
    finally:
        stream_task.cancel()
        with contextlib.suppress(Exception):
            await stream_task
        scheduler.shutdown(wait=False)
        with contextlib.suppress(Exception):
            from app.services.http_client import aclose_http_client
            await aclose_http_client()
        with contextlib.suppress(Exception):
            await bot.session.close()


async def _run_webhook(bot, dispatcher, settings) -> None:
    """Webhook-режим (один воркер): aiohttp слушает локально, Telegram шлёт
    апдейты на публичный HTTPS (nginx → этот порт). Поллинг не используется.
    Многоворкерность тут НЕ включается — для неё нужно вынести per-user
    состояние в общее хранилище (Redis), см. план."""
    from aiohttp import web
    from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

    logging.getLogger(__name__).info(
        "starting in WEBHOOK mode: %s%s → %s:%d",
        settings.webhook_base_url, settings.webhook_path,
        settings.webhook_host, settings.webhook_port,
    )
    secret = settings.webhook_secret or None
    url = settings.webhook_base_url.rstrip("/") + settings.webhook_path
    await bot.set_webhook(
        url=url,
        secret_token=secret,
        drop_pending_updates=False,
        allowed_updates=dispatcher.resolve_used_update_types(),
    )

    app = web.Application()
    SimpleRequestHandler(
        dispatcher=dispatcher, bot=bot, secret_token=secret,
    ).register(app, path=settings.webhook_path)
    setup_application(app, dispatcher, bot=bot)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.webhook_host, port=settings.webhook_port)
    await site.start()
    try:
        await asyncio.Event().wait()  # держим процесс до отмены
    finally:
        with contextlib.suppress(Exception):
            await bot.delete_webhook(drop_pending_updates=False)
        with contextlib.suppress(Exception):
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run_bot())
