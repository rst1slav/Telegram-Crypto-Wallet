import html as _html
import logging
from decimal import Decimal

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select, update

from app.db.models import (
    Account, AccountType, Currency, Jetton, Transaction, TransactionType, User,
)
from app.db.session import SessionLocal
from app.services.fx_service import FxService
from app.services.report_service import ReportService
from app.services.ton_service import TonService

log = logging.getLogger(__name__)

fx_service = FxService()
report_service = ReportService()
ton_service = TonService()

_bot_ref: Bot | None = None

# Макс. одновременных проверок/синков кошельков в одном цикле. После того как
# дешёвая проверка last_lt идёт БЕЗ DB-сессии (has_new_activity), пул перестал
# быть ограничителем — теперь потолок задаёт пропускная способность одного
# LiteBalancer/публичных liteserver. 30 — компромисс: быстрый скан, но не топим
# liteserver. (DB-сессию открывают лишь ~5% кошельков с реальной активностью.)
SYNC_CONCURRENCY = 30


def _shorten_addr(s: str | None) -> str:
    if not s:
        return "..."
    if len(s) <= 12:
        return s
    return f"{s[:5]}...{s[-4:]}"


async def _notify_new_incomes(bot: Bot) -> None:
    """
    Шлёт юзеру уведомление о каждом новом income-transaction (notified=False),
    после успешной отправки помечает notified=True. Конвертация суммы в
    базовую валюту юзера — через FxService + ton_price_usd.
    """
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(Transaction, Account, User, Jetton)
                .join(Account, Account.id == Transaction.account_id)
                .join(User, User.id == Transaction.user_id)
                .outerjoin(Jetton, Jetton.id == Transaction.jetton_id)
                .where(
                    Transaction.tx_type == TransactionType.INCOME,
                    Transaction.notified.is_(False),
                    Account.account_type == AccountType.TON_WALLET,
                )
                .order_by(Transaction.created_at.asc())
                .limit(50)
            )
        ).all()
        if not rows:
            return

        # Refund при удалении чека (memo='cheque-refund') — НЕ уведомляем
        # автора как «вы получили», деньги просто вернулись. Помечаем
        # notified=True молча, чтобы не плодили лишний шум в чат.
        # Payout при активации (memo='cheque-payout') — обычное deposit
        # уведомление получателю, оставляем как есть.
        refund_marker_ids = []
        cleaned: list = []
        for tx, acc, user, jetton in rows:
            if (tx.description or "").strip() == "cheque-refund":
                refund_marker_ids.append(tx.id)
                continue
            cleaned.append((tx, acc, user, jetton))
        if refund_marker_ids:
            await db.execute(
                update(Transaction).where(Transaction.id.in_(refund_marker_ids))
                .values(notified=True)
            )
            await db.commit()
        rows = cleaned
        if not rows:
            return

        # Дедуп по (account_id, event_id) — берём event_id ДО '#'-индекса
        # action'а, чтобы один TonAPI event с несколькими переводами в
        # наш кошелёк давал ровно одну нотификацию (как 1 транзакция в
        # tonviewer), а не по одной на каждый action_idx. Дополнительно
        # ловит гонку параллельного sync_transactions.
        seen_keys: set[tuple[int, str]] = set()
        deduped: list = []
        dup_ids: list[int] = []
        for tx, account, user, jetton in rows:
            event_id = (tx.external_tx_id or f"_id:{tx.id}").split("#", 1)[0]
            key = (account.id, event_id)
            if key in seen_keys:
                dup_ids.append(tx.id)
                continue
            seen_keys.add(key)
            deduped.append((tx, account, user, jetton))

        # Cross-batch дедуп: если в БД уже есть notified=True запись
        # по тому же (account_id, event_id) — нотификация уже ушла
        # раньше, новую дублирующую строку молча отмечаем notified=True.
        if deduped:
            ext_keys = [
                (acc.id, (tx.external_tx_id or "").split("#", 1)[0])
                for tx, acc, _u, _j in deduped
                if tx.external_tx_id
            ]
            if ext_keys:
                from sqlalchemy import or_, and_
                conds = [
                    and_(
                        Transaction.account_id == aid,
                        Transaction.external_tx_id.like(f"{eid}#%"),
                        Transaction.notified.is_(True),
                    )
                    for aid, eid in ext_keys
                ]
                already_notified = (
                    await db.execute(
                        select(
                            Transaction.account_id, Transaction.external_tx_id,
                        ).where(or_(*conds))
                    )
                ).all()
                already_keys = {
                    (aid, (ext or "").split("#", 1)[0])
                    for aid, ext in already_notified
                }
                fresh: list = []
                for tx, acc, user, jetton in deduped:
                    eid = (tx.external_tx_id or "").split("#", 1)[0]
                    if eid and (acc.id, eid) in already_keys:
                        dup_ids.append(tx.id)
                    else:
                        fresh.append((tx, acc, user, jetton))
                deduped = fresh
        if dup_ids:
            await db.execute(
                update(Transaction)
                .where(Transaction.id.in_(dup_ids))
                .values(notified=True)
            )
            await db.commit()
        rows = deduped

        # Один курс для всех уведомлений в батче, чтобы не дёргать API на каждое.
        try:
            uah_per_usd = await fx_service.latest_uah_per_usd(db)
        except Exception:
            uah_per_usd = None
        try:
            ton_price_usd = await ton_service.ton_price_usd()
        except Exception:
            ton_price_usd = None

        log.info("deposit notify: %d new incomes to process", len(rows))
        for tx, account, user, jetton in rows:
            try:
                log.info(
                    "deposit notify: processing tx_id=%s amount=%s currency=%s uid=%s",
                    tx.id, tx.amount, tx.currency, user.telegram_id,
                )
                # Выплаты по чекам показываются активатору мгновенно при
                # активации (_send_payout_received_now) — не дублируем.
                if (tx.description or "").strip() == "cheque-payout":
                    tx.notified = True
                    await db.commit()
                    log.info("deposit notify: skipped cheque-payout tx_id=%s", tx.id)
                    continue
                # Настройка уведомлений по конкретному кошельку.
                from app.services import notification_service as _notif
                _send_ok, _silent = await _notif.resolve(
                    db, user.id, f"wallet_{account.id}",
                )
                if not _send_ok:
                    tx.notified = True
                    await db.commit()
                    log.info("deposit notify: skipped (wallet off) tx_id=%s", tx.id)
                    continue
                base_ccy = user.base_currency.value if user.base_currency else "UAH"
                amount = Decimal(tx.amount or 0)
                # Считаем USD-эквивалент.
                if tx.currency == Currency.TON and ton_price_usd:
                    usd_value = amount * ton_price_usd
                elif tx.currency == Currency.USDT:
                    usd_value = amount  # стейбл 1:1
                else:
                    usd_value = None

                # Конвертация в базовую валюту юзера для отображения.
                base_amount: Decimal | None = None
                base_label = base_ccy
                if base_ccy == "UAH" and usd_value is not None and uah_per_usd:
                    base_amount = usd_value * uah_per_usd
                elif base_ccy == "USD" and usd_value is not None:
                    base_amount = usd_value
                elif usd_value is not None:
                    try:
                        from app.bot.handlers.profile import _get_base_per_usd
                        base_per_usd = await _get_base_per_usd(base_ccy)
                        if base_per_usd is not None:
                            base_amount = usd_value * base_per_usd
                    except Exception:
                        base_amount = None

                from app.bot.handlers.profile import (
                    _format_coin_amount, _ton_display_label,
                )
                from app.i18n import display_ticker
                from app.localization import t as _t
                _tu = _t.lang(getattr(user, "language", "ru"))
                amt_str = _format_coin_amount(amount)
                if tx.currency == Currency.OTHER:
                    # Тикер из jettons (FK). Legacy fallback — первое слово
                    # description (как было до фазы 1 нормализации) для
                    # строк, которые ещё не попали в backfill.
                    if jetton and jetton.ticker:
                        coin_sym = jetton.ticker.upper()
                    else:
                        coin_sym = ((tx.description or "").split(" ", 1)[0] or "?").upper()
                else:
                    coin_sym = tx.currency.value
                wallet_label = _ton_display_label(account)
                short_addr = _shorten_addr(account.external_ref)

                coin_disp = display_ticker(coin_sym)
                if base_amount is not None:
                    money_part = (
                        f"<b>{amt_str} {coin_disp} "
                        f"({base_amount:.2f} {base_label})</b>"
                    )
                else:
                    money_part = f"<b>{amt_str} {coin_disp}</b>"

                # external_tx_id = "{event_id}#{action_idx}". На слове
                # «получили» — ссылка на транзу, на адресе — ссылка на
                # сам адрес. Это разные страницы tonviewer.
                event_id = (tx.external_tx_id or "").split("#", 1)[0]
                tx_url = (
                    f"https://tonviewer.com/transaction/{event_id}"
                    if event_id else None
                )
                addr_url = (
                    f"https://tonviewer.com/{account.external_ref}"
                    if account.external_ref else None
                )
                received_word = (
                    f'<a href="{tx_url}">{_tu.DEP_RECEIVED_WORD}</a>'
                    if tx_url else _tu.DEP_RECEIVED_WORD
                )
                addr_part = (
                    f'<a href="{addr_url}">{_html.escape(short_addr)}</a>'
                    if addr_url
                    else f"<code>{_html.escape(short_addr)}</code>"
                )

                text = _tu.DEP_NOTIFY.format(
                    received=received_word,
                    money=money_part,
                    wallet=_html.escape(wallet_label),
                    addr=addr_part,
                )
                # Если в транзе был комментарий — приклеиваем строку
                # «💬 …» после пустой строки. Дефолтные плейсхолдеры
                # из ton_service._parse_action в качестве memo не считаем.
                desc = (tx.description or "").strip()
                if desc and desc not in {
                    "ton transfer", "USDT transfer", "USDC transfer",
                    "NOT transfer", "USD₮ transfer",
                }:
                    text += f"\n\n💬 {_html.escape(desc)}"
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=_tu.BTN_OPEN_WALLET,
                        callback_data=f"crypto:open_wallet:{account.id}",
                    ),
                ]])

                from app.bot.cards import send_received_card
                subtitle = (
                    f"{base_amount:,.2f} {base_label}".replace(",", " ")
                    if base_amount is not None else ""
                )

                # Помечаем notified=True И коммитим ДО фактической отправки —
                # иначе при гонке (два запуска воркера, рестарт между send и
                # commit) сообщение уходит повторно. Лучше потерять одно
                # уведомление при сбое Telegram, чем дублировать его.
                tx.notified = True
                await db.commit()

                # Если это выплата по чеку — пытаемся EDIT-нуть
                # «⏳ Идёт получение…» сообщение, заменив его настоящей
                # deposit-картинкой через link_preview. Это надёжнее
                # delete+send_new (последний оставлял оба сообщения если
                # bot.delete_message по какой-то причине падал).
                payout_pending_msg_id: int | None = None
                if (tx.description or "").strip() == "cheque-payout":
                    try:
                        from app.bot.handlers.cheques import _pending_payout_msgs
                        queue = _pending_payout_msgs.get(user.telegram_id, [])
                        if queue:
                            msg_id, _sym, _amt = queue.pop(0)
                            payout_pending_msg_id = msg_id
                            log.info(
                                "cheque payout: will edit pending msg=%s for uid=%s",
                                msg_id, user.telegram_id,
                            )
                    except Exception:
                        pass

                topic_id = getattr(account, "topic_id", None) or None
                card_kwargs = dict(
                    bot=bot,
                    chat_id=user.telegram_id,
                    amount=amount,
                    currency=coin_sym,
                    usd_value=usd_value,
                    base_label=subtitle,
                    caption=text,
                    reply_markup=keyboard,
                    parse_mode="HTML",
                    disable_notification=_silent,
                )
                # Cheque payout с pending msg → EDIT этого месседжа в
                # настоящую deposit-card. Edit гарантирует «нет двух
                # сообщений», даже если delete старого упал бы по
                # таймауту / правам.
                delivered = False
                if payout_pending_msg_id is not None:
                    try:
                        from aiogram.types import LinkPreviewOptions
                        from app.bot.cards import get_received_card_image_url
                        image_url = await get_received_card_image_url(
                            amount=amount, currency=coin_sym,
                            usd_value=usd_value, base_label=subtitle,
                        )
                        edit_kwargs = dict(
                            chat_id=user.telegram_id,
                            message_id=payout_pending_msg_id,
                            text=text,
                            reply_markup=keyboard,
                            parse_mode="HTML",
                        )
                        if image_url:
                            edit_kwargs["link_preview_options"] = LinkPreviewOptions(
                                url=image_url, prefer_large_media=True,
                                show_above_text=True,
                            )
                        await bot.edit_message_text(**edit_kwargs)
                        delivered = True
                        log.info(
                            "cheque payout: edited pending msg=%s for tx_id=%s",
                            payout_pending_msg_id, tx.id,
                        )
                    except Exception as exc_edit:
                        log.warning(
                            "cheque payout edit failed (%r) — falling back to delete+send",
                            exc_edit,
                        )
                        try:
                            await bot.delete_message(
                                user.telegram_id, payout_pending_msg_id,
                            )
                        except Exception:
                            pass

                # Тройной фоллбэк: (1) карточка в топик → (2) карточка в
                # корень → (3) обычный send_message без карточки. tx уже
                # помечен notified, потерять его легко — поэтому даже если
                # link-preview сломан, юзер ХОТЯ БЫ получит plain-текст.
                if delivered:
                    continue  # cheque-payout уже отправлен через edit
                try:
                    log.info(
                        "deposit notify: trying card → topic=%s coin=%s",
                        topic_id, coin_sym,
                    )
                    await send_received_card(
                        **card_kwargs, message_thread_id=topic_id,
                    )
                    delivered = True
                    log.info("deposit notify: card delivered for tx_id=%s", tx.id)
                except Exception as exc1:
                    log.warning(
                        "deposit notify card failed (topic=%s): %r — falling back",
                        topic_id, exc1,
                    )
                    try:
                        if topic_id is not None:
                            await send_received_card(**card_kwargs)
                            delivered = True
                        else:
                            raise exc1
                    except Exception as exc2:
                        log.warning(
                            "deposit notify card root-fallback failed: %r — "
                            "sending plain text", exc2,
                        )
                        plain_kwargs = dict(
                            chat_id=user.telegram_id, text=text,
                            reply_markup=keyboard, parse_mode="HTML",
                            disable_web_page_preview=True,
                            disable_notification=_silent,
                        )
                        try:
                            if topic_id is not None:
                                try:
                                    await bot.send_message(
                                        **plain_kwargs, message_thread_id=topic_id,
                                    )
                                except Exception:
                                    await bot.send_message(**plain_kwargs)
                            else:
                                await bot.send_message(**plain_kwargs)
                            delivered = True
                        except Exception as exc3:
                            log.exception(
                                "deposit notify: ALL fallbacks failed for tx_id=%s: %r",
                                tx.id, exc3,
                            )
                # Если все попытки доставки провалились — откатываем
                # notified=False чтобы следующий тик воркера попробовал
                # ещё раз вместо того чтоб потерять сообщение навсегда.
                if not delivered:
                    tx.notified = False
                    await db.commit()
                    log.info(
                        "deposit notify: tx_id=%s notified rolled back for retry",
                        tx.id,
                    )
            except Exception as exc:
                log.exception(
                    "deposit notify outer failure for tx_id=%s: %r", tx.id, exc,
                )


async def sync_external_accounts() -> None:
    import asyncio
    # 1) Список активных TON-кошельков читаем в коротком session'е.
    async with SessionLocal() as db:
        accounts = (
            await db.execute(
                select(Account).where(
                    Account.is_active.is_(True),
                    Account.account_type == AccountType.TON_WALLET,
                )
            )
        ).scalars().all()

    # 2) Каждый sync_transactions параллельно — у каждого своя AsyncSession.
    # ВАЖНО: ограничиваем параллелизм семафором. Без него gather по ВСЕМ
    # активным кошелькам открывал бы столько же DB-сессий и сетевых вызовов
    # одновременно — на сотнях кошельков это исчерпывает пул БД (30/процесс,
    # pool_timeout) и заваливает единственный LiteBalancer/публичные liteserver.
    # 20 < размер пула (30) и не топит liteserver; цикл всё равно успевает за
    # интервал (coalesce/max_instances=1 не дают наложиться).
    sem = asyncio.Semaphore(SYNC_CONCURRENCY)

    async def _sync_one(account):
        async with sem:
            try:
                # Дёшево (liteserver, БЕЗ DB-сессии) проверяем, была ли новая
                # активность. ~95% кошельков тут отсеиваются и НЕ занимают
                # коннект пула — сессию открываем только когда реально есть что
                # синкать. Это снимает пул как ограничитель скана.
                if not await ton_service.has_new_activity(account):
                    return
                async with SessionLocal() as db_local:
                    await ton_service.sync_transactions(db_local, account)
            except Exception as exc:
                log.warning("sync %s failed: %r", account.id, exc)

    if accounts:
        await asyncio.gather(*[_sync_one(a) for a in accounts])
    # Раньше отсюда вызывался _notify_new_incomes — теперь это
    # отдельный job (notify_loop) который крутится на своём интервале.
    # Если sync залип на 429-retry'ях, нотификации всё равно уходят
    # из уже синканных транзакций.


async def notify_loop() -> None:
    """
    Отдельный job: каждые ~5с шлёт уведомления по уже записанным в БД
    INCOME-транзакциям с notified=False. Не зависит от sync — если sync
    тормозит, нотификации всё равно уходят как только sync что-то
    записал, а не ждут пока ВСЕ кошельки досинкаются.
    """
    if _bot_ref is None:
        return
    try:
        # Массовые deposit-уведомления — низкий приоритет, чтобы под всплеском
        # они не «затыкали» интерактивные ответы живым юзерам (throttle-очередь).
        from app.bot.throttle import low_priority
        with low_priority():
            await _notify_new_incomes(_bot_ref)
    except Exception as exc:
        log.warning("notify_loop failed: %s", exc)


async def generate_daily_reports() -> None:
    async with SessionLocal() as db:
        users = (await db.execute(select(User))).scalars().all()
        for user in users:
            try:
                await report_service.generate_profile_chart(db, user.id, period="week")
            except Exception:
                continue


async def update_fx_rates() -> None:
    async with SessionLocal() as db:
        try:
            await fx_service.refresh_uah_usd(db)
        except Exception:
            return


# Популярные пары — пре-генерим их в фоне, чтобы первый инлайн-запрос юзера
# отдавался мгновенно из кэша.
_POPULAR_PAIRS: list[tuple[str, str]] = [
    ("TON", "USD"), ("TON", "USDT"), ("TON", "RUB"), ("TON", "UAH"),
    ("BTC", "USD"), ("ETH", "USD"),
    ("USD", "RUB"), ("USD", "UAH"), ("USD", "EUR"),
    ("EUR", "USD"),
]
_POPULAR_PERIODS = (1, 7, 30)
_POPULAR_LANGS = ("ru", "en", "uk")


async def prune_old_data() -> None:
    """
    Раз в сутки удаляет:
      • daily_rate_snapshots старше 90 дней (период % деки в profile считает по ≤30д)
      • balance_snapshots старше 365 дней
      • profile_snapshots старше 365 дней
      • generated_reports старше 30 дней + сам PNG-файл на диске
      • fx_rates вообще НЕ чистим тут — теперь это 1 строка/пара (UPSERT).
    Без TTL эти таблицы росли линейно во времени — после переезда на pg
    это были бы основные «жирные» таблицы.
    """
    import os as _os
    from datetime import datetime as _dt, timedelta as _td
    from sqlalchemy import delete as _delete
    from app.db.models import (
        BalanceSnapshot, DailyRateSnapshot, GeneratedReport, ProfileSnapshot,
    )

    now = _dt.utcnow()
    cutoffs = {
        DailyRateSnapshot: now - _td(days=90),
        BalanceSnapshot: now - _td(days=365),
        ProfileSnapshot: now - _td(days=365),
    }
    async with SessionLocal() as db:
        for model, cutoff in cutoffs.items():
            col = model.snapshot_at
            try:
                res = await db.execute(_delete(model).where(col < cutoff))
                if res.rowcount:
                    log.info("prune: deleted %d rows from %s", res.rowcount, model.__tablename__)
            except Exception as exc:
                log.warning("prune %s failed: %s", model.__tablename__, exc)

        # generated_reports — ещё и файл с диска. Каждый файл может быть
        # переиспользован новыми строками (одно имя для user_period_lang),
        # поэтому удаляем только если на диске действительно есть и
        # больше нет свежих строк с тем же file_path.
        cutoff_rep = now - _td(days=30)
        try:
            old_reports = (
                await db.execute(
                    select(GeneratedReport).where(GeneratedReport.created_at < cutoff_rep)
                )
            ).scalars().all()
            kill_paths: set[str] = set()
            ids: list[int] = []
            for rep in old_reports:
                ids.append(rep.id)
                kill_paths.add(rep.file_path)
            if ids:
                await db.execute(_delete(GeneratedReport).where(GeneratedReport.id.in_(ids)))
                log.info("prune: deleted %d rows from generated_reports", len(ids))
            # Файл удаляем только если в БД больше нет свежих ссылок на него.
            for p in kill_paths:
                still_used = (
                    await db.execute(
                        select(GeneratedReport.id).where(GeneratedReport.file_path == p).limit(1)
                    )
                ).first()
                if still_used:
                    continue
                try:
                    _os.unlink(p)
                except (FileNotFoundError, OSError):
                    pass
        except Exception as exc:
            log.warning("prune generated_reports failed: %s", exc)

        await db.commit()

    # После удалений — освобождаем страницы во freelist на диск через
    # incremental_vacuum. Работает только если БД создавалась/конвертировалась
    # с auto_vacuum=INCREMENTAL (см. _vacuum_after_phase2 в init_db).
    # VACUUM-команды нельзя гонять внутри транзакции — отдельный engine с
    # AUTOCOMMIT уровнем (`conn.execution_options(...)` на async-коннекте
    # был источником phase 3 бага).
    try:
        from sqlalchemy import text as _text
        from sqlalchemy.ext.asyncio import create_async_engine as _ce
        from app.config import get_settings as _gs
        _eng = _ce(_gs().database_url, isolation_level="AUTOCOMMIT")
        try:
            async with _eng.connect() as conn:
                await conn.execute(_text("PRAGMA incremental_vacuum"))
        finally:
            await _eng.dispose()
    except Exception as exc:
        log.warning("incremental_vacuum failed: %s", exc)


async def check_referral_payout_balance() -> None:
    """
    Раз в N минут смотрим баланс REFERRAL_PAYOUT_ADDRESS. Если USDT < $5
    или TON < 0.5 — шлём алерт админу (@rst1k) в личку. 6h-cooldown
    между алертами одного и того же типа чтобы не спамить.
    """
    if _bot_ref is None:
        return
    from app.services.referral_service import (
        REFERRAL_PAYOUT_ADDRESS, is_payout_configured,
    )
    if not is_payout_configured():
        return  # seed не задан → выплаты выключены, мониторить нечего
    from app.services.ton_service import (
        _lite_get_balance_nano, _lite_get_jetton_balance_minor,
    )
    from decimal import Decimal as _D
    USDT_MASTER = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
    USDT_THRESHOLD = _D("5")
    TON_THRESHOLD = _D("0.5")

    try:
        ton_nano = await _lite_get_balance_nano(REFERRAL_PAYOUT_ADDRESS)
        usdt_minor = await _lite_get_jetton_balance_minor(
            REFERRAL_PAYOUT_ADDRESS, USDT_MASTER,
        )
    except Exception as exc:
        log.warning("payout balance check: lite read failed: %r", exc)
        return
    ton_bal = _D(ton_nano or 0) / _D("1000000000")
    usdt_bal = _D(usdt_minor or 0) / _D("1000000")

    # Кому слать — ищем @rst1k в БД.
    target_uid = None
    async with SessionLocal() as db:
        from sqlalchemy import select as _sel
        row = (await db.execute(
            _sel(User).where(User.username == "rst1k").limit(1)
        )).scalar_one_or_none()
        if row:
            target_uid = row.telegram_id
    if not target_uid:
        log.warning("payout balance alert: @rst1k not found in users table")
        return

    import time as _time
    now = _time.time()
    cooldown = 6 * 3600.0
    last = _payout_alert_last_at

    async def _send_alert(kind: str, body: str) -> None:
        if now - last.get(kind, 0.0) < cooldown:
            return
        try:
            await _bot_ref.send_message(
                chat_id=target_uid,
                text=body,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            last[kind] = now
            log.info("payout balance alert sent (%s)", kind)
        except Exception as exc:
            log.warning("payout balance alert send failed: %r", exc)

    if usdt_bal < USDT_THRESHOLD:
        await _send_alert(
            "usdt",
            (
                "⚠️ <b>Реф-payout кошелёк</b>\n"
                f"USDT баланс: <b>{usdt_bal:.2f}</b> &lt; {USDT_THRESHOLD} USDT\n"
                f"Пополни <code>{REFERRAL_PAYOUT_ADDRESS}</code>"
            ),
        )
    if ton_bal < TON_THRESHOLD:
        await _send_alert(
            "ton",
            (
                "⚠️ <b>Реф-payout кошелёк</b>\n"
                f"TON баланс: <b>{ton_bal:.3f}</b> &lt; {TON_THRESHOLD} TON (нужен для газа)\n"
                f"Пополни <code>{REFERRAL_PAYOUT_ADDRESS}</code>"
            ),
        )


# Per-kind таймстампы последних алертов чтобы не спамить.
_payout_alert_last_at: dict[str, float] = {}


async def check_service_wallet_balances() -> None:
    """TON-баланс служебных кошельков: treasury чеков (батч-выплаты), gas-sponsor
    (докидки газа), P2P escrow (релизы). Они ПЛАТЯТ ГАЗ за операции — если TON
    кончится, операции молча падают/копятся в реконсиляции. Алертим админу при
    балансе < порога (cooldown 6ч, чтобы не спамить)."""
    if _bot_ref is None:
        return
    from app.services.ton_service import _lite_get_balance_nano
    from app.services.cheque_service import TREASURY_ADDRESS
    from app.config import get_settings as _gs
    from decimal import Decimal as _D
    s = _gs()
    TON_THRESHOLD = _D("0.5")
    wallets = [
        ("treasury чеков", (TREASURY_ADDRESS or "").strip()),
        ("gas-sponsor", (getattr(s, "gas_sponsor_address", "") or "").strip()),
        ("P2P escrow", (getattr(s, "p2p_escrow_address", "") or "").strip()),
    ]
    # Кому слать — @rst1k.
    target_uid = None
    async with SessionLocal() as db:
        from sqlalchemy import select as _sel
        row = (await db.execute(
            _sel(User).where(User.username == "rst1k").limit(1)
        )).scalar_one_or_none()
        if row:
            target_uid = row.telegram_id
    if not target_uid:
        return

    import time as _time
    now = _time.time()
    cooldown = 6 * 3600.0
    for name, addr in wallets:
        if not addr:
            continue
        try:
            nano = await _lite_get_balance_nano(addr)
        except Exception as exc:
            log.warning("svc wallet balance check %s failed: %r", name, exc)
            continue
        ton = _D(nano or 0) / _D("1000000000")
        if ton >= TON_THRESHOLD:
            continue
        kind = f"svcwallet:{addr}"
        if now - _payout_alert_last_at.get(kind, 0.0) < cooldown:
            continue
        try:
            await _bot_ref.send_message(
                chat_id=target_uid, parse_mode="HTML",
                disable_web_page_preview=True,
                text=(
                    f"⚠️ <b>Служебный кошелёк: {name}</b>\n"
                    f"TON баланс: <b>{ton:.3f}</b> &lt; {TON_THRESHOLD} TON (нужен на газ)\n"
                    f"Пополни <code>{addr}</code>"
                ),
            )
            _payout_alert_last_at[kind] = now
            log.info("svc wallet alert sent (%s, %.3f TON)", name, ton)
        except Exception as exc:
            log.warning("svc wallet alert send failed: %r", exc)


async def prune_card_storage() -> None:
    """
    Удаляет старые PNG/WEBP/META из двух папок с карточками:

      • /var/lib/moneybot-cards — публичный хостинг для link-preview
        (content-addressed). Telegram кэширует превью на своей стороне,
        активные ссылки регулярно обновляют mtime через upload_image
        (см. _content_id в web.py). 30 дней — щедрый буфер: за это время
        любая «свежая» ссылка точно будет переаплоадена и mtime обновится.

      • ./cards — локальный файловый кэш (render_to_disk, pie-чарты P&L,
        rate/conv-карточки в file-режиме). Чисто регенерируемый кэш, без
        хостинга, поэтому буфер короче (7 дней).

    Раньше чистилась только первая папка; вторая росла безгранично и
    однажды забила диск под 100% — /upload начал отдавать 500, и
    link-preview карточки перестали появляться ВЕЗДЕ.
    """
    import time as _time
    from pathlib import Path as _Path

    targets = (
        (_Path("/var/lib/moneybot-cards"), 30 * 24 * 3600),
        (_Path("cards"), 7 * 24 * 3600),
    )
    now = _time.time()
    deleted = 0
    failed = 0
    for storage, max_age in targets:
        if not storage.is_dir():
            continue
        cutoff = now - max_age
        for p in storage.iterdir():
            try:
                if not p.is_file():
                    continue
                if p.stat().st_mtime >= cutoff:
                    continue
                p.unlink()
                deleted += 1
            except Exception:
                failed += 1
    if deleted or failed:
        log.info(
            "card-storage prune: deleted %d, failed %d", deleted, failed,
        )


async def prewarm_fx_charts() -> None:
    """
    Раз в N минут — фоновая пред-генерация rate-карточек для популярных пар
    по всем периодам и языкам. Чтобы кэш был всегда тёплый.
    """
    # Импорт здесь чтобы не плодить циклы: handlers/transactions импортит scheduler.
    try:
        from app.bot.handlers.transactions import _build_and_cache_fx_chart
    except Exception:
        return
    for base, target in _POPULAR_PAIRS:
        for period in _POPULAR_PERIODS:
            for lang in _POPULAR_LANGS:
                try:
                    await _build_and_cache_fx_chart(None, base, target, lang, period)
                except Exception:
                    continue


async def subscription_maintenance() -> None:
    """Напоминания об истечении подписок (за 1д/12ч), авто-продление и
    гашение истёкших (+ удаление из привязанной группы)."""
    if _bot_ref is None:
        return
    try:
        from app.bot.handlers.subscriptions import run_subscription_maintenance
        await run_subscription_maintenance(_bot_ref)
    except Exception as exc:
        log.warning("subscription_maintenance failed: %s", exc)


async def reconcile_cheques() -> None:
    """Чинит чеки оптимистичного режима: ретраит зависшие выплаты, отменяет
    неотфондированные чеки (фоновый перевод не завершился из-за рестарта/сбоя)."""
    try:
        from app.services import cheque_service
        await cheque_service.reconcile_pending(_bot_ref)
    except Exception as exc:
        log.warning("reconcile_cheques failed: %s", exc)


async def flush_cheque_payouts() -> None:
    """Батч-флашер (#2): шлёт накопленные выплаты чеков одной batch-транзой."""
    try:
        from app.services import cheque_service
        await cheque_service.flush_payouts()
    except Exception as exc:
        log.warning("flush_cheque_payouts failed: %s", exc)


async def p2p_payment_timeouts() -> None:
    """Уведомляет стороны P2P-сделок с истёкшим сроком оплаты (+ кнопка спора)."""
    if _bot_ref is None:
        return
    try:
        from app.bot.handlers.p2p_market import check_payment_timeouts
        await check_payment_timeouts(_bot_ref)
    except Exception as exc:
        log.warning("p2p_payment_timeouts failed: %s", exc)


async def p2p_deactivate_underfunded() -> None:
    """Деактивирует P2P sell-объявления, под которые больше не хватает крипты."""
    if _bot_ref is None:
        return
    try:
        from app.bot.handlers.p2p_ads import deactivate_underfunded_ads
        await deactivate_underfunded_ads(_bot_ref)
    except Exception as exc:
        log.warning("p2p_deactivate_underfunded failed: %s", exc)


async def prune_memory_caches() -> None:
    """Чистит безлимитные in-memory кэши хендлеров, чтобы они не росли вечно."""
    try:
        from app.bot.handlers import profile as _p, transactions as _tx, cheques as _cq
        for mod in (_p, _tx, _cq):
            try:
                mod.prune_caches()
            except Exception as exc:
                log.warning("prune_caches(%s) failed: %s", mod.__name__, exc)
    except Exception as exc:
        log.warning("prune_memory_caches failed: %s", exc)


def create_scheduler(*, bot: Bot | None = None) -> AsyncIOScheduler:
    global _bot_ref
    _bot_ref = bot
    scheduler = AsyncIOScheduler()
    scheduler.add_job(update_fx_rates, "cron", hour=3, minute=0)
    # Интервал sync'а зависит от суммарного RPS-бюджета пула ключей.
    #   • N free-ключей × 1 RPS = N RPS  → interval = max(5, 15 / N)
    #   • TON_API_TIER=lite (10 RPS) и выше → 5с независимо от N
    #   • Без ключей → 30с (public-tier ≈ 1 rps на IP)
    import os as _os
    from app.services.tonapi_pool import count as _key_count
    tier = (_os.getenv("TON_API_TIER", "") or "").lower().strip()
    if not tier:
        try:
            from app.config import get_settings as _gs
            tier = (getattr(_gs(), "ton_api_tier", "free") or "free").lower().strip()
        except Exception:
            tier = "free"
    n = _key_count()
    if n == 0:
        interval_sec = 30
    elif tier in {"lite", "standard", "plus", "heavy", "custom"}:
        interval_sec = 5
    else:
        # Free × N keys → шкала интервала, минимум 5с.
        interval_sec = max(5, int(15 / max(1, n)))
    scheduler.add_job(
        sync_external_accounts, "interval", seconds=interval_sec,
        max_instances=1, coalesce=True,
    )
    # Отдельный job для нотификаций по income — крутится агрессивно (3с),
    # не зависит от sync. Если sync застрял на 429-retry'ях, нотификации
    # всё равно уходят как только sync что-то записал в БД.
    scheduler.add_job(
        notify_loop, "interval", seconds=3,
        max_instances=1, coalesce=True,
    )
    log.info(
        "scheduler: sync interval = %ds (ton_api_keys=%d, tier=%s), notify = 3s",
        interval_sec, n, tier,
    )
    scheduler.add_job(generate_daily_reports, "cron", hour=4, minute=0)
    # Прун снапшотов / отчётов — раз в сутки в 04:30 UTC, после
    # generate_daily_reports.
    scheduler.add_job(prune_old_data, "cron", hour=4, minute=30)
    # Прун публичного card-storage (`/var/lib/moneybot-cards`) — раз в
    # сутки в 04:45 UTC. Файлы старше 30 дней удаляются. Сейчас там 1.6 GB,
    # будет освобождаться лениво каждый день.
    scheduler.add_job(prune_card_storage, "cron", hour=4, minute=45)
    # Пре-генерация популярных карточек — каждые 25 минут (TTL кэша 30 мин).
    scheduler.add_job(prewarm_fx_charts, "interval", minutes=25)
    # Мониторинг баланса реф-payout кошелька — каждые 30 минут.
    scheduler.add_job(
        check_referral_payout_balance, "interval", minutes=30,
        max_instances=1, coalesce=True,
    )
    # Мониторинг TON-баланса служебных кошельков (treasury/sponsor/escrow) —
    # каждые 30 минут (A1).
    scheduler.add_job(
        check_service_wallet_balances, "interval", minutes=30,
        max_instances=1, coalesce=True,
    )
    # Обслуживание подписок (напоминания/авто-продление/истечение) — каждые 30 мин.
    scheduler.add_job(
        subscription_maintenance, "interval", minutes=30,
        max_instances=1, coalesce=True,
    )
    # Батч-флашер выплат чеков (#2) — раз в 3с собирает накопленные активации
    # в одну batch-транзу с treasury (до 100 получателей). max_instances=1 не
    # даёт пачкам накладываться (seqno).
    scheduler.add_job(
        flush_cheque_payouts, "interval", seconds=3,
        max_instances=1, coalesce=True,
    )
    # Реконсиляция чеков оптимистичного режима — каждую минуту.
    scheduler.add_job(
        reconcile_cheques, "interval", minutes=1,
        max_instances=1, coalesce=True,
    )
    # P2P: уведомления о просроченной оплате сделок — каждую минуту.
    scheduler.add_job(
        p2p_payment_timeouts, "interval", minutes=1,
        max_instances=1, coalesce=True,
    )
    # P2P: деактивация sell-объявлений с недостатком крипты — каждые 10 минут.
    scheduler.add_job(
        p2p_deactivate_underfunded, "interval", minutes=10,
        max_instances=1, coalesce=True,
    )
    # Чистка in-memory кэшей — каждые 30 минут.
    scheduler.add_job(
        prune_memory_caches, "interval", minutes=30,
        max_instances=1, coalesce=True,
    )
    return scheduler
