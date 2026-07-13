import asyncio
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import html
import logging
import re
from time import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy import and_, select

from app.bot.keyboards import (
    crypto_create_success_keyboard,
    crypto_deposit_help_keyboard,
    crypto_deposit_keyboard,
    crypto_display_mode_keyboard,
    crypto_empty_keyboard,
    crypto_import_prompt_keyboard,
    crypto_info_with_copy_keyboard,
    crypto_main_keyboard,
    crypto_reorder_keyboard,
    crypto_book_back_keyboard,
    crypto_book_delete_confirm_keyboard,
    crypto_send_addr_book_keyboard,
    crypto_send_addr_keyboard,
    crypto_send_addr_own_keyboard,
    crypto_send_addr_recents_keyboard,
    crypto_send_amount_keyboard,
    crypto_send_coins_keyboard,
    crypto_send_confirm_keyboard,
    crypto_send_memo_keyboard,
    crypto_send_processing_keyboard,
    crypto_new_wallet_menu_keyboard,
    crypto_rename_keyboard,
    crypto_settings_keyboard,
    crypto_unlink_confirm_keyboard,
    profile_crypto_keyboard,
    profile_period_keyboard,
)
from app.bot.panel import ack
from app.bot.panel import push_photo_panel, push_text_panel
from app.bot import pending_state
from app.db.models import Account, AccountType, ProfileSnapshot
from app.db.session import SessionLocal
from app.i18n import display_ticker, t
from app.services.fx_service import FxService
from app.services.keyed_lock import keyed_lock
from app.services.ledger_service import LedgerService
from app.services.report_service import ReportService
from app.services.security import SecretCipher
from app.services.ton_service import TonService

log = logging.getLogger(__name__)

router = Router(name="profile")
ledger = LedgerService()
report_service = ReportService()
fx_service = FxService()
ton_service = TonService()
_profile_snapshot_cache: dict[int, dict] = {}
_profile_view_by_user: dict[int, str] = {}
_pending_crypto_seed_import: set[int] = set()
_pending_crypto_create_addr: dict[int, str] = {}
_current_wallet_idx: dict[int, int] = {}
_current_coin_page: dict[int, int] = {}
_balance_display_mode: dict[int, str] = {}  # user_id → "all" | "min1usd"
_pending_crypto_rename: dict[int, int] = {}  # user_id → wallet account_id
_pending_crypto_seed_only: set[int] = set()  # user_id → awaiting seed-only import
_pending_crypto_addr_only: set[int] = set()  # user_id → awaiting address-only import
# Кэш цен в USD за единицу монеты. Используется как fallback, когда API
# временно не возвращает котировку, — чтобы стоимость в скобках не пропадала.
# Ключ — символ монеты в верхнем регистре.
_last_unit_price_usd: dict[str, Decimal] = {}
# Запас на отклонение relay-комиссии в gasless-режиме: на main и fee leg
# tonapi берёт по своей комиссии, и если Max впритык — fee leg не пройдёт.
# Резервируем 0.05 USDT-эквивалента сверху от комиссии, чтобы хватило.
# После успешной отправки запоминаем «исходящие в полёте» суммы по
# (account_id, symbol). render_crypto_main вычитает их из ончейн-баланса,
# чтобы юзер сразу видел новую цифру и не пытался отправить второй раз.
# Запись очищается, когда ончейн-баланс сам стал <= cached - pending
# (значит сеть применила нашу транзу).
# Структура: account_id → {sym → {"amount": Decimal, "baseline": Decimal}}
# baseline = ончейн-баланс на момент когда мы добавили pending.
_pending_outgoing: dict[int, dict[str, dict[str, Decimal]]] = {}


def _add_pending_outgoing(account_id: int, sym: str, amount: Decimal, baseline: Decimal) -> None:
    bucket = _pending_outgoing.setdefault(account_id, {})
    sym = (sym or "").upper()
    prev = bucket.get(sym)
    if prev:
        bucket[sym] = {
            "amount": prev["amount"] + amount,
            "baseline": min(prev["baseline"], baseline),
        }
    else:
        bucket[sym] = {"amount": amount, "baseline": baseline}


def _rollback_pending_outgoing(account_id: int, sym: str, amount: Decimal) -> None:
    """Если отправка упала — снимаем зарегистрированный pending."""
    bucket = _pending_outgoing.get(account_id)
    if not bucket:
        return
    sym = (sym or "").upper()
    entry = bucket.get(sym)
    if not entry:
        return
    new_amt = entry["amount"] - amount
    if new_amt <= 0:
        bucket.pop(sym, None)
        if not bucket:
            _pending_outgoing.pop(account_id, None)
    else:
        entry["amount"] = new_amt


def _apply_pending(account_id: int, sym: str, onchain: Decimal) -> Decimal:
    """
    Возвращает оптимистичный баланс = onchain - pending, и очищает
    pending когда сеть нагнала (onchain уже отражает наш перевод).
    """
    bucket = _pending_outgoing.get(account_id)
    if not bucket:
        return onchain
    entry = bucket.get((sym or "").upper())
    if not entry:
        return onchain
    pending = entry["amount"]
    baseline = entry["baseline"]
    # Если ончейн упал хотя бы на половину pending — считаем что транза
    # применилась, и забываем про неё.
    if onchain <= baseline - pending / 2:
        bucket.pop((sym or "").upper(), None)
        if not bucket:
            _pending_outgoing.pop(account_id, None)
        return onchain
    return max(Decimal("0"), onchain - pending)
# Промежуточное состояние свапа в экране переупорядочивания.
# user_id → выбранный account_id (ждём №-нажатие) или None.
_pending_reorder_pick: dict[int, int] = {}

# Send-flow state. Один объект на юзера, на каждом шаге обновляется.
# Поля: wallet_id, symbol, balance, min_amt, fee, amount, address, memo, step.
_send_state: dict[int, dict] = {}
_send_coin_page: dict[int, int] = {}
_pending_send_amount: set[int] = set()
_pending_send_addr: set[int] = set()
_pending_send_memo: set[int] = set()

# Address-book flow state.
#   _book_recents_cache[uid] = список адресов на текущем экране «недавние»
#   _book_pending_addr: ждём адрес кошелька (шаг 1 add_pre)
#   _book_pending_label[uid] = (address, return_to)  ждём название
#       return_to ∈ {"book", "wallet"}: куда уйти после успешного добавления.
#   _last_send_recipient[uid] = последний адрес отправки (для «добавить после»).
_book_recents_cache: dict[int, list[str]] = {}
_book_pending_addr: set[int] = set()
_book_pending_label: dict[int, tuple[str, str]] = {}
_last_send_recipient: dict[int, str] = {}

# Минимальная сумма перевода на TON-сети — фикс. константа в TON, остальные
# монеты конвертим по их usd_price.
SEND_MIN_USD = Decimal("0.1")  # минималка отправки в USD-эквиваленте
# Комиссия: процент от суммы отправления, зажатый в [$0.05; $0.20].
#   в GRAM (TON)    — 0.5%
#   в отправляемой  — 0.6%
SEND_FEE_PCT_TON = Decimal("0.005")
SEND_FEE_PCT_SAME = Decimal("0.006")
SEND_FEE_MIN_USD = Decimal("0.05")  # минимальная комиссия за отправку
SEND_FEE_CAP_USD = Decimal("0.2")   # потолок комиссии за отправку
# Человекочитаемые проценты для UI.
SEND_FEE_PCT_TON_LABEL = "0.5%"
SEND_FEE_PCT_SAME_LABEL = "0.6%"

COINS_PER_PAGE = 8
COIN_LINKS: dict[str, str] = {
    "TON": "https://ton.org/",
    "USDT": "https://tether.to/",
}
_TON_RAW_RE = re.compile(r"^-?\d+:[a-fA-F0-9]{64}$")
_TON_FRIENDLY_RE = re.compile(r"^[A-Za-z0-9_-]{48}$")
_cipher = SecretCipher()

BALANCE_CACHE_TTL_SECONDS = 60
# Минимум секунд между ручными «🔄 Обновить» одного юзера. Без throttle юзер
# может зажать кнопку и спамить через cache-invalidate → каждый клик дёргает
# TonAPI/CoinGecko, и мы ловим 429 на все подряд.
PROFILE_REFRESH_COOLDOWN_SECONDS = 15
_profile_refresh_last: dict[int, float] = {}
# Anti-abuse: лимит на создание НОВЫХ кошельков ботом (seed генерится
# свежий). Импорт по seed/адресу — без лимита. Окно — последние 24 часа.
WALLET_CREATE_LIMIT_PER_DAY = 10
_wallet_create_timestamps: dict[int, list[float]] = {}


def _wallet_create_check(uid: int) -> tuple[bool, int]:
    """
    Возвращает (allowed, remaining_after). allowed=False → лимит исчерпан,
    кошелёк создавать нельзя. Не инкрементирует — это делает _wallet_create_record.
    """
    import time as _time
    now = _time.time()
    ts = _wallet_create_timestamps.setdefault(uid, [])
    ts[:] = [t for t in ts if now - t < 86400]
    if len(ts) >= WALLET_CREATE_LIMIT_PER_DAY:
        return False, 0
    return True, WALLET_CREATE_LIMIT_PER_DAY - len(ts) - 1


def _wallet_create_record(uid: int) -> None:
    """Помечает что юзер успешно создал кошелёк сейчас."""
    import time as _time
    _wallet_create_timestamps.setdefault(uid, []).append(_time.time())


def prune_caches() -> None:
    """Периодическая чистка in-memory кэшей профиля (зовётся планировщиком),
    чтобы они не росли бесконечно при большом числе юзеров."""
    import time as _t
    now = _t.time()
    for uid in list(_profile_snapshot_cache.keys()):
        ent = _profile_snapshot_cache.get(uid)
        if not ent or now - ent.get("at", 0) > BALANCE_CACHE_TTL_SECONDS * 4:
            _profile_snapshot_cache.pop(uid, None)
    for uid in list(_profile_refresh_last.keys()):
        if now - _profile_refresh_last.get(uid, 0) > 86400:
            _profile_refresh_last.pop(uid, None)
    for uid in list(_wallet_create_timestamps.keys()):
        ts = [t for t in _wallet_create_timestamps.get(uid, []) if now - t < 86400]
        if ts:
            _wallet_create_timestamps[uid] = ts
        else:
            _wallet_create_timestamps.pop(uid, None)
    # Прочие per-uid словари без таймстампов — страховочный size-cap.
    for d in (_send_state, _book_recents_cache, _last_send_recipient,
              _current_wallet_idx, _pending_outgoing):
        if len(d) > 20000:
            d.clear()


_pending_profile_text_update: set[int] = set()
_custom_profile_text: dict[int, str] = {}


def _cancel_pending(uid: int) -> None:
    """Снять все «жду сообщение» состояния профиля/кошелька (навигация/команда)."""
    _pending_profile_text_update.discard(uid)
    _pending_crypto_seed_import.discard(uid)
    _pending_crypto_create_addr.pop(uid, None)
    _pending_crypto_rename.pop(uid, None)
    _pending_crypto_seed_only.discard(uid)
    _pending_crypto_addr_only.discard(uid)
    _pending_send_amount.discard(uid)
    _pending_send_addr.discard(uid)
    _pending_send_memo.discard(uid)
    _book_pending_addr.discard(uid)
    _book_pending_label.pop(uid, None)


pending_state.register_canceler(_cancel_pending)


def _shorten(s: str | None) -> str:
    if not s:
        return "..."
    if len(s) <= 12:
        return s
    return f"{s[:5]}...{s[-4:]}"


_AUTO_PAN_LABEL_RE = re.compile(r"^\d{4}\.\.\.\d{4}$")
# Stale shortened-ref pattern, e.g. "VsMOl...sNg3" — has letters, NOT a real PAN.
_STALE_REF_LABEL_RE = re.compile(r"^[A-Za-z0-9]{3,}\.\.\.[A-Za-z0-9]{3,}$")


def _is_legacy_default(name: str | None) -> bool:
    """True for empty / 'TON wallet' auto-default labels."""
    return not name or name in {"TON wallet"}


def _is_custom_user_name(name: str | None) -> bool:
    """True if the user has actually set a custom display name."""
    if _is_legacy_default(name):
        return False
    if _AUTO_PAN_LABEL_RE.match(name):
        return False
    if _STALE_REF_LABEL_RE.match(name):
        return False
    return True


def _ton_display_label(acc) -> str:
    """Pick label for a TON wallet row: custom name → shortened address."""
    if _is_custom_user_name(acc.display_name):
        return acc.display_name
    return _shorten(acc.external_ref)


_PERIOD_DAYS = {"week": 7, "month": 30, "year": 365}


def _is_valid_ton_address(address: str) -> bool:
    a = (address or "").strip()
    return bool(_TON_RAW_RE.match(a) or _TON_FRIENDLY_RE.match(a))


def _looks_like_seed_phrase(seed: str) -> bool:
    words = [w for w in seed.strip().split() if w]
    return len(words) in {12, 15, 18, 21, 24}


def _generate_seed_phrase(word_count: int = 24) -> str:
    """TON wallets use their own 24-word mnemonic scheme (not standard BIP39)."""
    try:
        from tonsdk.crypto import mnemonic_new
        return " ".join(mnemonic_new(24))
    except Exception:
        # Fallback only — should never trigger in production.
        from mnemonic import Mnemonic
        return Mnemonic("english").generate(strength=256)


def _derive_ton_address(seed: str) -> str | None:
    """
    Синхронная деривация дефолтного W5R1-адреса (как у Tonkeeper / @wallet).
    Для свежесозданного кошелька он ещё не активирован — берём именно W5R1,
    т.к. этот формат ожидают современные клиенты при первом импорте.
    """
    words = [w.strip().lower() for w in (seed or "").split() if w.strip()]
    if len(words) not in {12, 15, 18, 21, 24}:
        return None
    # BIP39-сиды (12/15/18/21 слов) — не TON-native mnemonic; деривируем через
    # мультипутевой резолвер и берём первого кандидата (W5R1).
    if len(words) != 24:
        try:
            from app.services.wallet_derive import derive_all_candidates
            cands = derive_all_candidates(" ".join(words))
            return cands[0] if cands else None
        except Exception:
            return None
    try:
        from tonutils.contracts.wallet.versions.v5 import WalletV5R1
        from tonutils.clients import ToncenterClient
        from ton_core.contrib.types import NetworkGlobalID
        client = ToncenterClient(network=NetworkGlobalID.MAINNET)
        wallet, _, _, _ = WalletV5R1.from_mnemonic(client, words, validate=False)
        return wallet.address.to_str(
            is_user_friendly=True, is_bounceable=False, is_url_safe=True,
        )
    except Exception:
        pass
    # Фоллбэк — V4R2 через tonsdk (если tonutils по какой-то причине не загрузился).
    try:
        from tonsdk.contract.wallet import Wallets, WalletVersionEnum
        _, _, _, wallet = Wallets.from_mnemonics(words, WalletVersionEnum.v4r2, 0)
        return wallet.address.to_string(True, True, True)
    except Exception:
        return None


async def _ensure_first_wallet(
    db, user_id: int, *, bot=None, telegram_id: int | None = None,
    lang: str | None = None,
) -> None:
    """Auto-create one wallet (+ дополнительно auto-topic в Threaded Mode чате)
    на самом первом /start, чтобы интерфейс не был пустым.

    Если бот в Threaded Mode (включается в @BotFather), private-чат с
    юзером поддерживает топики через тот же `createForumTopic` API.
    Создаём топик «Кошелёк», биндим к нему созданный аккаунт. При
    отказе API (Threaded Mode выключен / не поддерживается) — просто
    оставляем аккаунт без topic_id, юзер увидит root-панель как раньше.
    """
    from sqlalchemy import select as _select
    from app.db.models import Account as _Account
    ever_had = (
        await db.execute(
            _select(_Account.id)
            .where(_Account.user_id == user_id, _Account.account_type == AccountType.TON_WALLET)
            .limit(1)
        )
    ).scalar_one_or_none()
    if ever_had:
        return
    seed = _generate_seed_phrase(24)
    address = _derive_ton_address(seed)
    if not address:
        return
    account = await ton_service.link_wallet(db, user_id, address)
    account.encrypted_secret = _cipher.encrypt(seed)
    account.is_favorite = True
    account.sort_order = 1
    await db.commit()

    # Авто-топик для нового аккаунта, если бот в Threaded Mode.
    if bot is None or telegram_id is None:
        return
    try:
        topic_name = t("crypto.my_wallet", lang or "ru")
        topic = await bot.create_forum_topic(
            chat_id=telegram_id,
            name=topic_name,
        )
        if topic and getattr(topic, "message_thread_id", None):
            account.topic_id = int(topic.message_thread_id)
            await db.commit()
            log.info(
                "first wallet: auto-created topic %s for user=%s",
                topic.message_thread_id, telegram_id,
            )
    except Exception as exc:
        # Threaded Mode выключен / не поддерживается. Не падаем — юзер
        # просто увидит root-панель. Логируем один раз для диагностики.
        log.info(
            "first wallet: topic auto-create skipped (%r) — leaving topic_id=NULL",
            exc,
        )


async def _recover_user_topics(
    db, user_id: int, *, bot=None, telegram_id: int | None = None,
    lang: str | None = None, username: str | None = None,
) -> None:
    """Пересоздаёт форум-топики юзера в НОВОМ боте после переезда (та же БД,
    новый токен). Старые `Account.topic_id` указывают на топики чата со старым
    ботом — в новом чате их нет. Пробегаем по активным кошелькам с topic_id,
    создаём свежие топики (`createForumTopic`) и перепривязываем. Идемпотентно
    через таблицу TopicMigration: одна строка на юзера = «уже восстановлено».

    Безопасно при выключенном Threaded Mode: если самый первый createForumTopic
    падает (режим недоступен), выходим БЕЗ маркера — попробуем снова на следующем
    /start (вдруг режим включат). Если падает топик после успешного — обнуляем
    его topic_id (кошелёк станет «глобальным», но не повиснет на мёртвом топике).
    """
    if bot is None or telegram_id is None:
        return
    from app.db.models import TopicMigration

    already = (await db.execute(
        select(TopicMigration.id).where(TopicMigration.user_id == user_id).limit(1)
    )).scalar_one_or_none()
    if already:
        return

    # Только «старые» кошельки (созданы >5 мин назад) — чтобы не гоняться с
    # _ensure_first_wallet, который у нового юзера создаёт кошелёк+топик прямо
    # сейчас (его topic_id свежий и реальный, восстанавливать не нужно).
    cutoff = datetime.utcnow() - timedelta(minutes=5)
    accounts = (await db.execute(
        select(Account)
        .where(
            Account.user_id == user_id,
            Account.account_type == AccountType.TON_WALLET,
            Account.is_active.is_(True),
            Account.topic_id.is_not(None),
            Account.created_at < cutoff,
        )
        .order_by(Account.sort_order, Account.id)
    )).scalars().all()

    created_any = False
    new_threads: list[int] = []  # свежие thread_id — отрисуем в них кошельки
    for acc in accounts:
        name = (acc.display_name or t("crypto.my_wallet", lang or "ru"))[:128]
        try:
            topic = await bot.create_forum_topic(chat_id=telegram_id, name=name)
        except Exception as exc:
            if not created_any:
                # Threaded Mode, вероятно, ещё не включён в @BotFather —
                # не ставим маркер, повторим на следующем /start.
                log.info(
                    "topic recovery skipped for user=%s (%r) — will retry",
                    user_id, exc,
                )
                return
            # Режим работает, но конкретный топик не создался — делаем кошелёк
            # глобальным, чтобы он не висел на несуществующем топике.
            acc.topic_id = None
            log.warning("topic recovery: create failed for acc=%s (%r)", acc.id, exc)
            continue
        if topic and getattr(topic, "message_thread_id", None):
            acc.topic_id = int(topic.message_thread_id)
            created_any = True
            new_threads.append(int(topic.message_thread_id))
        else:
            acc.topic_id = None

    db.add(TopicMigration(user_id=user_id))
    await db.commit()
    log.info(
        "topic recovery done for user=%s: %d wallet(s) processed",
        user_id, len(accounts),
    )

    # Отрисовываем кошелёк в каждый воссозданный топик — иначе тема пустая
    # (без панели и кнопок). render_crypto_main по thread_id сам находит
    # привязанный кошелёк. Делаем после commit, чтобы привязки были видны.
    await _render_recovered_wallets(
        bot=bot, telegram_id=telegram_id, username=username, threads=new_threads,
    )


async def _render_recovered_wallets(
    *, bot, telegram_id: int, username: str | None, threads: list[int],
) -> None:
    """Рисует панель кошелька в каждый из воссозданных топиков (по thread_id)."""
    if not threads:
        return
    from app.bot.panel import set_current_thread_id
    for thread_id in threads:
        try:
            set_current_thread_id(thread_id)
            await render_crypto_main(
                bot=bot, chat_id=telegram_id, panel_user_id=telegram_id,
                telegram_id=telegram_id, username=username, force_new=True,
            )
        except Exception as exc:
            log.warning(
                "topic recovery: render failed thread=%s tg=%s (%r)",
                thread_id, telegram_id, exc,
            )
    set_current_thread_id(None)


# Гард восстановления топиков: чтобы не запускать его дважды для одного юзера
# (in-flight) и не дёргать БД на каждом апдейте уже мигрированного (done-кэш).
_recovery_done: set[int] = set()
_recovery_inflight: set[int] = set()


async def maybe_recover_topics(
    bot, telegram_id: int, username: str | None = None,
) -> None:
    """Идемпотентно (и безопасно в фоне) восстанавливает топики переехавшего
    юзера. Можно дёргать на ЛЮБОМ апдейте: in-memory гард + маркер TopicMigration
    не дают повторов. Маркер ставится только при успехе, поэтому неудачная
    попытка (юзер ещё не стартовал нового бота / транзиентный сбой) повторится
    на следующем апдейте — без этого восстановление зависело от единственного
    чистого /start и часто не срабатывало."""
    if telegram_id in _recovery_done or telegram_id in _recovery_inflight:
        return
    _recovery_inflight.add(telegram_id)
    try:
        from app.db.models import TopicMigration
        from app.db.session import SessionLocal
        from app.services.ledger_service import LedgerService

        lg = LedgerService()
        async with SessionLocal() as db:
            user = await lg.ensure_user(db, telegram_id, username)
            marker = (await db.execute(
                select(TopicMigration.id).where(
                    TopicMigration.user_id == user.id
                ).limit(1)
            )).scalar_one_or_none()
            if marker:
                _recovery_done.add(telegram_id)
                return
            await _recover_user_topics(
                db, user.id, bot=bot, telegram_id=telegram_id,
                lang=getattr(user, "language", None),
                username=getattr(user, "username", None),
            )
            marker = (await db.execute(
                select(TopicMigration.id).where(
                    TopicMigration.user_id == user.id
                ).limit(1)
            )).scalar_one_or_none()
            if marker:
                _recovery_done.add(telegram_id)
    except Exception:
        log.exception("maybe_recover_topics failed for tg=%s", telegram_id)
    finally:
        _recovery_inflight.discard(telegram_id)


async def create_wallet_for_topic(
    db, user_id: int, topic_id: int | None, *, make_favorite: bool = False,
):
    """Создаёт новый TON-кошелёк (свежий seed) и привязывает к `topic_id`.

    Нужно, когда юзер активирует чек в топике, где кошелька ещё нет — деньги
    должны прийти в этот топик, а не в чужой favorite-кошелёк. Возвращает
    Account или None при сбое деривации."""
    seed = _generate_seed_phrase(24)
    address = _derive_ton_address(seed)
    if not address:
        return None
    account = await ton_service.link_wallet(db, user_id, address)
    account.encrypted_secret = _cipher.encrypt(seed)
    if topic_id:
        account.topic_id = int(topic_id)
    if make_favorite:
        account.is_favorite = True
    await db.commit()
    await db.refresh(account)
    log.info(
        "create_wallet_for_topic: user=%s topic=%s addr=%s",
        user_id, topic_id, address,
    )
    return account


def _wallet_display_name(acc, lang: str) -> str:
    """Bare wallet name (no emoji, no address) — uses custom name or i18n default."""
    if _is_custom_user_name(acc.display_name):
        return acc.display_name
    return t("crypto.my_wallet", lang)


def _coin_emoji(symbol: str | None) -> str:
    """Эмодзи для монеты в тексте: 💎 TON, 💵 USDT/USDC, 🪙 остальные.
    Обычный эмодзи (для подписей КНОПОК, где HTML-теги недопустимы)."""
    s = (symbol or "").upper()
    if s == "TON":
        return "💎"
    if s in {"USDT", "USDC", "USD₮", "DAI", "BUSD", "TUSD"}:
        return "💵"
    return "🪙"


def _coin_emoji_html(symbol: str | None) -> str:
    """Кастом-иконка монеты для HTML-ТЕКСТА (<tg-emoji> по тикеру:
    USDT/ETH/BTC/SOL — свои, TON → 💎, прочие → дефолтная)."""
    from app.bot.emoji import coin_tg
    return coin_tg(symbol, _coin_emoji(symbol))


def _format_coin_amount(amount: Decimal) -> str:
    """Format coin balance: trim trailing zeros, keep up to 9 significant decimals."""
    q = amount.quantize(Decimal("0.000000001"))
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


async def _get_base_per_usd(base_ccy: str) -> Decimal | None:
    """Сколько единиц base_ccy за 1 USD. Использует тот же источник, что и инлайн-конвертер."""
    ccy = (base_ccy or "USD").upper()
    if ccy == "USD":
        return Decimal("1")
    # Импорт здесь чтобы не плодить циклы (transactions импортит profile тоже).
    from app.bot.handlers.transactions import _usd_rate_for
    try:
        usd_per_ccy = await _usd_rate_for(ccy)
    except Exception:
        usd_per_ccy = None
    if usd_per_ccy is None or usd_per_ccy <= 0:
        return None
    return Decimal("1") / Decimal(str(usd_per_ccy))


# Знаки валют для коротких подписей в скобках балансов.
_CCY_SYMBOL: dict[str, str] = {
    "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CNY": "¥",
    "UAH": "₴", "RUB": "₽", "BYN": "Br", "PLN": "zł", "UZS": "сум",
    "KZT": "₸", "TRY": "₺", "TON": "TON",
}


def _convert_usd_to_base(
    amount_usd: Decimal, base_ccy: str, base_per_usd: Decimal | None,
) -> tuple[Decimal, str]:
    """Конвертирует USD в base_ccy. При None курсе — фоллбэк в USD."""
    if base_per_usd is None:
        return amount_usd, "USD"
    ccy = (base_ccy or "USD").upper()
    return amount_usd * base_per_usd, ccy


def _ccy_short(label: str) -> str:
    """Короткий тег валюты для отображения в скобках: '$', '₴', 'EUR' и т.п."""
    return _CCY_SYMBOL.get(label.upper(), label.upper())


def _attach_ccy(num_str: str, label: str) -> str:
    """Приклеивает валюту к числу по правилу: знак-глиф — впритык ДО суммы
    ($1, ₴40, €1); текстовый код — ПОСЛЕ с пробелом (1 USD, 40 TON)."""
    sym = _ccy_short(label)
    return f"{num_str} {sym}" if sym.isalpha() else f"{sym}{num_str}"


def _round_nice_base(v: Decimal) -> Decimal:
    """Округление для витрины лимитов/комиссий.

    Крупные суммы — до десятков (9274.39 → 9270), чтобы не пестрить копейками;
    мелкие — до значащих, чтобы лимит не схлопнулся в ноль (0.41 ₴ остаётся 0.41)."""
    if v <= 0:
        return Decimal("0")
    if v >= 10:
        return (v / 10).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * 10
    if v >= 1:
        return v.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _fmt_plain_amount(v: Decimal) -> str:
    """Число без хвостовых нулей: 40, 0.41, 1."""
    s = format(v, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


async def fmt_usd_in_base(amount_usd: Decimal, base_ccy: str) -> str:
    """USD-сумму → строка в базовой валюте юзера, округлённая для витрины.

    Примеры: base=USD → '$1'; base=UAH → '40 ₴'. При недоступном курсе —
    фоллбэк в USD ('$1'). Использовать ВЕЗДЕ, где показываем суммы-лимиты или
    комиссии в абсолютном выражении (см. правило в памяти)."""
    base_per_usd = await _get_base_per_usd(base_ccy)
    amt, label = _convert_usd_to_base(amount_usd, base_ccy, base_per_usd)
    num = _fmt_plain_amount(_round_nice_base(amt))
    return _attach_ccy(num, label)


async def send_fee_schedule_lines(base_ccy: str) -> list[str]:
    """Строки витрины комиссий отправки (с потолком в базовой валюте)."""
    cap = await fmt_usd_in_base(SEND_FEE_CAP_USD, base_ccy)
    return [
        t.SEND_FEE_LINE_GRAM.format(pct=SEND_FEE_PCT_TON_LABEL, cap=cap),
        t.SEND_FEE_LINE_SAME.format(pct=SEND_FEE_PCT_SAME_LABEL, cap=cap),
    ]


async def swap_fee_schedule_lines(base_ccy: str) -> list[str]:
    """Строки витрины ступенчатых комиссий обмена (пороги в базовой валюте)."""
    t100 = await fmt_usd_in_base(Decimal("100"), base_ccy)
    t1000 = await fmt_usd_in_base(Decimal("1000"), base_ccy)
    return [
        t.SWAP_FEE_LINE_1.format(t=t100),
        t.SWAP_FEE_LINE_2.format(t=t100),
        t.SWAP_FEE_LINE_3.format(t=t1000),
    ]


async def _render_deposit_screen(
    *,
    bot,
    chat_id: int,
    uid: int,
    uname: str | None,
    callback,
    qr_shown: bool,
) -> None:
    """
    Рисует экран пополнения. Если qr_shown=True — генерим QR и шлём как
    link preview через наш веб-сервис, иначе показываем только текст.
    """
    thread_id = getattr(getattr(callback, "message", None), "message_thread_id", None)

    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        topic_acc = None
        if thread_id:
            topic_acc = await ledger.get_account_by_topic(
                db, user_id=user.id, topic_id=thread_id,
            )
        accounts = await ledger.get_active_accounts_by_type(
            db, user.id, AccountType.TON_WALLET,
        )

    try:
        ack(callback)
    except TelegramBadRequest:
        pass

    if topic_acc is None and not accounts:
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return

    if topic_acc is not None:
        acc = topic_acc
    else:
        idx = _current_wallet_idx.get(uid, 0)
        if idx < 0 or idx >= len(accounts):
            idx = 0
        acc = accounts[idx]
    addr = acc.external_ref or ""

    text = (
        f"<b>{t('crypto.deposit.title', lang)}</b>\n\n"
        + t("crypto.deposit.body", lang).format(addr=html.escape(addr))
    )

    keyboard = crypto_deposit_keyboard(lang, qr_shown=qr_shown)

    qr_url: str | None = None
    if qr_shown:
        try:
            from app.services.qr_service import render_wallet_qr
            from app.bot.handlers.transactions import _upload_card_to_web
            png_bytes = render_wallet_qr(addr)
            qr_url = await _upload_card_to_web(
                png_bytes,
                title=f"QR — {addr[:8]}…",
                description="TON deposit QR",
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("QR render failed: %s", exc)
            qr_url = None

    if qr_url:
        # Шлём через push_text_panel с link_preview — превью с QR появится сверху.
        from aiogram.types import LinkPreviewOptions
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(
                url=qr_url, prefer_large_media=True, show_above_text=True,
            ),
        )
    else:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
            disable_web_preview=True,
        )


async def render_wallet_settings_screen(
    *, bot: Bot, chat_id: int, uid: int, uname: str | None,
    force_new: bool = False,
) -> None:
    """
    Экран «🔧 Настройки кошелька» (crypto:settings + команда /wsettings).
    Выделено в отдельную функцию чтобы переиспользовать из callback'а и
    из команды.
    """
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        wallets = await ledger.get_active_accounts_by_type(
            db, user.id, AccountType.TON_WALLET,
        )
        wallets_count = len(wallets)
        if wallets:
            primaries = [w for w in wallets if getattr(w, "is_favorite", False)]
            if not primaries:
                keeper = min(wallets, key=lambda w: w.id)
                keeper.is_favorite = True
                await db.commit()
            elif len(primaries) > 1:
                keeper = min(primaries, key=lambda w: w.id)
                for w in primaries:
                    if w.id != keeper.id:
                        w.is_favorite = False
                await db.commit()
            wallets = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )
        from app.bot.panel import get_current_thread_id
        _thread_id = get_current_thread_id()
        current_wallet = None
        if _thread_id and wallets:
            bound = await ledger.get_account_by_topic(db, user.id, _thread_id)
            if bound is not None:
                current_wallet = next(
                    (w for w in wallets if w.id == bound.id), None,
                )
        if current_wallet is None and wallets:
            idx = max(0, min(_current_wallet_idx.get(uid, 0), len(wallets) - 1))
            current_wallet = wallets[idx]
        current_is_primary = (
            bool(current_wallet.is_favorite) if current_wallet else False
        )
    mode = _balance_display_mode.get(uid, "all")
    mode_label = t(
        "crypto.display.min1usd_short" if mode == "min1usd" else "crypto.display.all_short",
        lang,
    )
    text = (
        f"<b>{t('crypto.settings_title', lang)}</b>\n\n"
        + t("crypto.display_status", lang, mode=mode_label)
    )
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text,
        reply_markup=crypto_settings_keyboard(
            lang, has_wallet=wallets_count > 0,
            is_primary=current_is_primary,
        ),
        parse_mode="HTML",
        force_new=force_new,
    )


async def render_crypto_main(
    *,
    force_new: bool = False,
    bot: Bot,
    chat_id: int,
    panel_user_id: int,
    telegram_id: int,
    username: str | None,
    wallet_idx: int | None = None,
    coin_page: int | None = None,
    with_back_to_menu: bool = False,
) -> None:
    from app.bot.panel import get_current_thread_id
    thread_id = get_current_thread_id()

    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, telegram_id, username)
        lang = getattr(user, "language", "ru") or "ru"
        base_ccy = user.base_currency.value if user.base_currency else "USD"
        if thread_id:
            # В топике кошелёк ровно один — привязанный к этому thread_id.
            bound = await ledger.get_account_by_topic(db, user.id, thread_id)
            accounts = [bound] if bound else []
        else:
            accounts = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )

    # Курс в базовую валюту юзера — для конвертации общих и поштучных сумм.
    base_per_usd = await _get_base_per_usd(base_ccy)

    wallets = [(acc.id, _ton_display_label(acc)) for acc in accounts]

    if not accounts:
        # Dedicated empty state — no wallet at all.
        text = (
            f"<b>{t('crypto.empty.title', lang)}</b>\n\n"
            f"{t('crypto.empty.subtitle', lang)}"
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=panel_user_id,
            text=text,
            reply_markup=crypto_empty_keyboard(lang),
            parse_mode="HTML",
            disable_web_preview=True,
        )
        _profile_view_by_user[panel_user_id] = "crypto"
        return

    if wallet_idx is None:
        wallet_idx = _current_wallet_idx.get(panel_user_id, 0)
    wallet_idx = max(0, min(wallet_idx, len(wallets) - 1))
    _current_wallet_idx[panel_user_id] = wallet_idx
    _profile_view_by_user[panel_user_id] = "crypto"

    display_mode = _balance_display_mode.get(panel_user_id, "all")
    coins: list[dict] = []  # [{symbol, amount, usd_value, always_show}]
    if accounts:
        acc = accounts[wallet_idx]
        try:
            ton_bal_task = ton_service.get_live_balance_ton(acc)
            jets_task = ton_service.get_jettons_detailed(acc, none_on_fail=True)
            price_task = ton_service.ton_price_usd()
            ton_bal, jets, ton_price = await asyncio.gather(ton_bal_task, jets_task, price_task)
        except Exception:
            ton_bal, jets, ton_price = None, None, None
        # jets is None → TonAPI не отдал жетоны (429). Тогда тянем стейблы с
        # liteserver, чтобы USDT не показывался как 0 при живом балансе.
        jets_failed = jets is None
        if jets is None:
            jets = []
        lite_stables: dict | None = None
        if jets_failed or not any(
            (j.get("symbol") or "").upper() in {"USDT", "USD₮"} for j in jets
        ):
            try:
                lite_stables = await ton_service.get_stable_balances_lite(acc)
            except Exception:
                lite_stables = None

        raw_ton_amount = ton_bal if ton_bal is not None else Decimal("0")
        # Оптимистично применяем pending по TON
        ton_amount = _apply_pending(acc.id, "TON", raw_ton_amount)
        # Если API вернул свежую цену TON — кэшируем за единицу для будущих
        # фоллбэков. Иначе пытаемся взять прошлую известную и хотя бы
        # приблизительно показать сумму — пользователю важнее увидеть какие-то
        # цифры, чем пустую скобку.
        if ton_price is not None:
            _last_unit_price_usd["TON"] = ton_price
            ton_usd = ton_amount * ton_price
        elif ton_amount == 0:
            ton_usd = Decimal("0")
        elif "TON" in _last_unit_price_usd:
            ton_usd = ton_amount * _last_unit_price_usd["TON"]
        else:
            ton_usd = None
        coins.append({
            "symbol": "TON",
            "amount": ton_amount,
            "usd_value": ton_usd,
            "always_show": True,
        })

        def _coin_usd(sym: str, amount: Decimal, usd_value: Decimal | None) -> Decimal | None:
            """Кэшируем unit-price на удачных тиках и переиспользуем при пустых."""
            sym_key = (sym or "").upper()
            if usd_value is not None and amount > 0:
                try:
                    _last_unit_price_usd[sym_key] = usd_value / amount
                except Exception:
                    pass
                return usd_value
            if amount == 0:
                return Decimal("0")
            cached = _last_unit_price_usd.get(sym_key)
            if cached is not None:
                return amount * cached
            return None

        usdt_entry = next((j for j in jets if (j["symbol"] or "").upper() in {"USDT", "USD₮"}), None)
        # Фоллбэк на liteserver-баланс USDT, если TonAPI не отдал (429/cold).
        usdt_lite_amt = (lite_stables or {}).get("USDT") if lite_stables else None
        if usdt_entry:
            adj = _apply_pending(acc.id, "USDT", usdt_entry["amount"])
            coins.append({
                "symbol": "USDT",
                "amount": adj,
                "usd_value": _coin_usd("USDT", adj, usdt_entry["usd_value"] * (adj / usdt_entry["amount"]) if usdt_entry["amount"] else usdt_entry["usd_value"]),
                "always_show": True,
            })
        elif usdt_lite_amt is not None and usdt_lite_amt > 0:
            adj = _apply_pending(acc.id, "USDT", usdt_lite_amt)
            coins.append({
                "symbol": "USDT",
                "amount": adj,
                "usd_value": _coin_usd("USDT", adj, adj),  # стейбл 1:1 USD
                "always_show": True,
            })
        else:
            coins.append({
                "symbol": "USDT",
                "amount": Decimal("0"),
                "usd_value": Decimal("0"),
                "always_show": True,
            })

        for jet in jets:
            sym = (jet["symbol"] or "").upper()
            if sym in {"USDT", "USD₮", "TON"}:
                continue
            if jet["amount"] <= 0:
                continue
            adj = _apply_pending(acc.id, sym, jet["amount"])
            coins.append({
                "symbol": jet["symbol"],
                "amount": adj,
                "usd_value": _coin_usd(jet["symbol"], adj, jet["usd_value"] * (adj / jet["amount"]) if jet["amount"] else jet["usd_value"]),
                "always_show": False,
            })

    # Apply display-mode filter.
    if display_mode == "min1usd":
        coins = [
            c for c in coins
            if c["usd_value"] is not None and c["usd_value"] >= Decimal("1")
        ]

    # Pagination state.
    total_pages = max(1, (len(coins) + COINS_PER_PAGE - 1) // COINS_PER_PAGE)
    if coin_page is None:
        coin_page = _current_coin_page.get(panel_user_id, 1)
    coin_page = max(1, min(coin_page, total_pages))
    _current_coin_page[panel_user_id] = coin_page

    page_start = (coin_page - 1) * COINS_PER_PAGE
    page_coins = coins[page_start:page_start + COINS_PER_PAGE]

    # Build text.
    lines: list[str] = []
    if accounts:
        acc = accounts[wallet_idx]
        name = _wallet_display_name(acc, lang)
        short_addr = _shorten(acc.external_ref)
        addr_url = f"https://tonviewer.com/{acc.external_ref}"
        lines.append(
            f'<b>👛 {html.escape(name)}</b> '
            f'(<a href="{addr_url}">{html.escape(short_addr)}</a>)'
        )

        total_usd = sum(
            (c["usd_value"] for c in coins if c["usd_value"] is not None), Decimal("0")
        )
        total_in_base, base_label = _convert_usd_to_base(
            total_usd, base_ccy, base_per_usd,
        )
        lines.append(f"<b>= {_attach_ccy(f'{total_in_base:.2f}', base_label)}</b>")
        lines.append("")

        for i, c in enumerate(page_coins):
            if i > 0:
                lines.append("")
            sym = c["symbol"] or "?"
            sym_escaped = html.escape(display_ticker(sym))
            link = COIN_LINKS.get(sym.upper())
            bold_name = f"<b>{sym_escaped}</b>"
            name_part = f'<a href="{link}">{bold_name}</a>' if link else bold_name
            amt_str = _format_coin_amount(c["amount"])
            line = f"{_coin_emoji_html(sym)} {name_part}: {amt_str} {sym_escaped}"
            if c["usd_value"] is not None:
                in_base, lbl = _convert_usd_to_base(
                    c["usd_value"], base_ccy, base_per_usd,
                )
                line += f" ({_attach_ccy(f'{in_base:.2f}', lbl)})"
            lines.append(line)
    else:
        lines.append(t("profile.crypto.empty", lang))

    await push_text_panel(
        bot=bot,
        chat_id=chat_id,
        user_id=panel_user_id,
        text="\n".join(lines),
        reply_markup=crypto_main_keyboard(
            wallets=wallets,
            current_idx=wallet_idx,
            lang=lang,
            coin_page=coin_page,
            coin_total_pages=total_pages,
            is_favorite=bool(accounts[wallet_idx].is_favorite) if accounts else False,
            current_address=accounts[wallet_idx].external_ref if accounts else None,
            topic_mode=bool(thread_id),
            with_back_to_menu=with_back_to_menu,
        ),
        parse_mode="HTML",
        disable_web_preview=True,
        force_new=force_new,
    )


async def _fetch_wallet_coins(acc) -> tuple[list[dict], Decimal | None]:
    """Роутер по сети кошелька: TON — своя логика, прочие — через ChainAdapter.

    Возвращает (coins, native_price_usd). coins — список dict с полями:
      symbol, amount (Decimal), usd_value (Decimal|None), unit_usd (Decimal|None).
    Используется и в send-flow, и в render_crypto_main."""
    chain = (getattr(acc, "chain", "ton") or "ton").lower()
    if chain != "ton":
        from app.services.chains import get_adapter
        return await get_adapter(chain).get_coins(acc)
    return await _ton_wallet_coins(acc)


async def _ton_wallet_coins(acc) -> tuple[list[dict], Decimal | None]:
    """TON-логика балансов (баланс TON + жетоны + стейблы с liteserver-фолбэком)."""
    try:
        ton_bal, jets, ton_price = await asyncio.gather(
            ton_service.get_live_balance_ton(acc),
            ton_service.get_jettons_detailed(acc, none_on_fail=True),
            ton_service.ton_price_usd(),
        )
    except Exception:
        ton_bal, jets, ton_price = None, None, None
    # jets is None → TonAPI не отдал жетоны (429). Берём стейблы (USDT/USDC) с
    # liteserver, чтобы они не пропадали из send/cheque-выбора. Если TonAPI
    # отдал список без стейблов — тоже подстрахуемся liteserver'ом.
    jets_failed = jets is None
    if jets is None:
        jets = []
    if jets_failed or not any(
        (j.get("symbol") or "").upper() in {"USDT", "USD₮", "USDC"} for j in jets
    ):
        try:
            lite = await ton_service.get_stable_balances_lite(acc)
        except Exception:
            lite = None
        for _sym, _amt in (lite or {}).items():
            if _amt and _amt > 0 and not any(
                (j.get("symbol") or "").upper().replace("₮", "T") == _sym for j in jets
            ):
                # стейбл 1:1 USD, decimals 6, master из whitelist
                jets.append({
                    "symbol": _sym, "amount": _amt, "usd_value": _amt,
                    "master_address": "", "decimals": 6,
                })

    # Если живой запрос цены TON упал — используем последнюю известную из кэша,
    # иначе fee_amt считается как 0.10/None = 0 и в UI показывается "0 TON".
    if not ton_price or ton_price <= 0:
        cached = _last_unit_price_usd.get("TON")
        if cached and cached > 0:
            ton_price = cached
    if ton_price and ton_price > 0:
        _last_unit_price_usd["TON"] = ton_price

    ton_amount = ton_bal if ton_bal is not None else Decimal("0")
    coins: list[dict] = [{
        "symbol": "TON",
        "amount": ton_amount,
        "usd_value": (ton_amount * ton_price) if ton_price else None,
        "unit_usd": ton_price,
    }]
    for jet in jets:
        sym = (jet["symbol"] or "").upper().replace("₮", "T")
        unit = None
        if jet["amount"] and jet["amount"] > 0 and jet["usd_value"] is not None:
            try:
                unit = jet["usd_value"] / jet["amount"]
            except Exception:
                unit = None
        coins.append({
            "symbol": sym or "?",
            "amount": jet["amount"],
            "usd_value": jet["usd_value"],
            "unit_usd": unit,
            "master_address": jet.get("master_address", ""),
            "decimals": jet.get("decimals", 9),
        })
    return coins, ton_price


def _coin_min_amount(symbol: str, unit_usd: Decimal | None, ton_price: Decimal | None) -> Decimal:
    """Минимум для отправки в данной монете — конвертим SEND_MIN_USD по цене."""
    sym = symbol.upper()
    if sym == "TON":
        unit = ton_price
    elif sym in {"USDT", "USDC", "DAI"}:
        unit = Decimal("1")
    else:
        unit = unit_usd
    if not unit or unit <= 0:
        return SEND_MIN_USD  # дегенеративный fallback (без курса)
    return (SEND_MIN_USD / unit).quantize(Decimal("0.0000001"))


def _send_fee_pct(fee_mode: str) -> Decimal:
    return SEND_FEE_PCT_TON if fee_mode == "ton" else SEND_FEE_PCT_SAME


def _send_fee_pct_label(fee_mode: str) -> str:
    return SEND_FEE_PCT_TON_LABEL if fee_mode == "ton" else SEND_FEE_PCT_SAME_LABEL


def _coin_fee(
    symbol: str, unit_usd: Decimal | None, ton_price: Decimal | None,
    *, fee_mode: str = "same", amount_usd: Decimal | None = None,
) -> tuple[Decimal, str]:
    """
    (fee_amount, fee_symbol). Комиссия — процент от суммы отправления (в USD)
    с потолком $1, конвертированный в валюту комиссии:
      fee_mode='ton'  → 0.5%, валюта комиссии — TON (GRAM).
      fee_mode='same' → 0.6%, валюта комиссии — та же, что и отправление.

    `amount_usd` — USD-эквивалент отправляемой суммы. Если None (сумма ещё
    не введена) — комиссия = 0; реальное значение пересчитывается в
    `_recompute_send_fee` после ввода суммы.
    """
    sym = symbol.upper()
    target_sym = "TON" if fee_mode == "ton" else sym

    if target_sym == "TON":
        unit = ton_price
    elif target_sym in {"USDT", "USDC", "DAI"}:
        unit = Decimal("1")  # стейблы 1:1
    else:
        unit = unit_usd

    if not unit or unit <= 0 or amount_usd is None or amount_usd <= 0:
        return Decimal("0"), target_sym

    fee_usd = amount_usd * _send_fee_pct(fee_mode)
    # Зажимаем комиссию в коридор [$0.05; $0.20].
    if fee_usd < SEND_FEE_MIN_USD:
        fee_usd = SEND_FEE_MIN_USD
    elif fee_usd > SEND_FEE_CAP_USD:
        fee_usd = SEND_FEE_CAP_USD
    fee = (fee_usd / unit).quantize(Decimal("0.00000001"))
    return fee, target_sym


def _recompute_send_fee(coin: dict, amount: Decimal, ton_price: Decimal | None) -> None:
    """Пересчитывает coin['fee_amt'] по фактической сумме отправления.

    Режим оплаты комиссии (ton/same) был зафиксирован в coin['fee_mode'] на
    экране выбора монеты (с учётом доступности TON на газ)."""
    unit_usd = coin.get("unit_usd")
    amount_usd = (amount * unit_usd) if unit_usd and unit_usd > 0 else None
    fee_amt, fee_sym = _coin_fee(
        coin["symbol"], unit_usd, ton_price,
        fee_mode=coin.get("fee_mode", "same"), amount_usd=amount_usd,
    )
    coin["fee_amt"] = fee_amt
    coin["fee_sym"] = fee_sym


def _send_max_amount(coin: dict, sym: str) -> Decimal:
    """Максимум для отправки с учётом процентной комиссии и газ-резерва.

    Если комиссия в той же монете — ищем A такое, что A + fee(A) ≤ баланс,
    где fee(A) = min(pct·A, $1). Если комиссия в TON (другая монета) — она
    не съедает баланс жетона, отправляем весь баланс."""
    if coin["fee_sym"] != sym:
        return coin["amount"]
    gas_reserve = Decimal("0.02") if sym == "TON" else Decimal("0")
    avail = max(Decimal("0"), coin["amount"] - gas_reserve)
    unit_usd = coin.get("unit_usd")
    pct = _send_fee_pct(coin.get("fee_mode", "same"))
    a0 = avail / (Decimal("1") + pct)  # некэпированный случай
    if unit_usd and unit_usd > 0 and a0 * unit_usd * pct > SEND_FEE_CAP_USD:
        cap_coin = SEND_FEE_CAP_USD / unit_usd  # комиссия упёрлась в потолок $0.30
        return max(Decimal("0"), avail - cap_coin)
    return max(Decimal("0"), a0)


async def _render_send_pick_coin(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    from app.bot.panel import get_current_thread_id
    thread_id = get_current_thread_id()
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        fee_mode = getattr(user, "fee_payment_mode", "same") or "same"
        base_ccy = user.base_currency.value if user.base_currency else "USD"
        if thread_id:
            # В топике кошелёк ровно один — привязанный к этому thread_id.
            # _current_wallet_idx тут НЕЛЬЗЯ доверять: он глобальный на
            # юзера и мог указывать на кошелёк из другого топика.
            bound = await ledger.get_account_by_topic(db, user.id, thread_id)
            accounts = [bound] if bound else []
        else:
            accounts = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )
    if not accounts:
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return
    if thread_id:
        acc = accounts[0]
    else:
        idx = max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
        acc = accounts[idx]
    coins, ton_price = await _fetch_wallet_coins(acc)

    # Сколько TON на кошельке — нужно, чтобы решить, можно ли реально платить
    # комиссию в TON, или TON-баланса не хватит и нужен gasless (где fee leg
    # имеет смысл только в той же валюте, что и сам перевод).
    ton_bal_actual = next(
        (c["amount"] for c in coins if c["symbol"].upper() == "TON"),
        Decimal("0"),
    ) or Decimal("0")
    # ~0.05 TON на gas + ~0.10 на саму комиссию в TON. Если меньше — для жетона
    # native-send упадёт даже при достаточном жетоне (gas неоткуда взять), и
    # gasless-relay у TonAPI вернёт 400. Поэтому переключаемся на 'same'.
    _MIN_TON_FOR_TON_FEE = Decimal("0.15")

    # Фильтр: только то, что покрывает минимум + комиссию.
    available: list[dict] = []
    for c in coins:
        # Учитываем оптимистичное списание уже отправленных, но ещё не
        # подтверждённых сетью переводов — иначе юзер отправит второй раз по
        # «старому» балансу (двойная трата), пока первая транза не в блоке.
        c = {**c, "amount": _apply_pending(acc.id, c["symbol"], c["amount"] or Decimal("0"))}
        if not c["amount"] or c["amount"] <= 0:
            continue
        # Для жетонов: если юзер выбрал «комиссия в TON», но TON-баланса не
        # хватит для оплаты газа — автоматически считаем комиссию в самой
        # отправляемой валюте, чтобы gasless-relay смог провести транзакцию.
        is_jetton = c["symbol"].upper() != "TON"
        eff_fee_mode = fee_mode
        if is_jetton and fee_mode == "ton" and ton_bal_actual < _MIN_TON_FOR_TON_FEE:
            eff_fee_mode = "same"
        min_amt = _coin_min_amount(c["symbol"], c["unit_usd"], ton_price)
        # Сумма ещё не введена — fee_amt здесь плейсхолдер (0); реальное
        # значение пересчитается в _recompute_send_fee после ввода суммы.
        fee_amt, fee_sym = _coin_fee(
            c["symbol"], c["unit_usd"], ton_price, fee_mode=eff_fee_mode,
        )
        # Чтобы вывести жетон — нужен ещё TON-газ. Не отсекаем тут (это проверим
        # при выборе), но минимум по самому жетону должен влезать.
        if c["amount"] >= min_amt:
            available.append({
                **c,
                "min_amt": min_amt,
                "fee_amt": fee_amt,
                "fee_sym": fee_sym,
                "fee_mode": eff_fee_mode,
            })
    available.sort(key=lambda x: (x["usd_value"] or Decimal("0")), reverse=True)

    body_lines: list[str] = [f"<b>{t('crypto.send.title', lang)}</b>", ""]
    for c in available:
        sym = c["symbol"]
        disp = html.escape(display_ticker(sym))
        amt_str = _format_coin_amount(c["amount"])
        link = COIN_LINKS.get(sym.upper())
        name = f'<a href="{link}"><b>{disp}</b></a>' if link else f"<b>{disp}</b>"
        body_lines.append(f"{_coin_emoji_html(sym)} {name}: {amt_str} {disp}")
    min_base = await fmt_usd_in_base(SEND_MIN_USD, base_ccy)
    body_lines.append("")
    body_lines.append(
        t("crypto.send.min_line", lang).format(amt=min_base)
    )
    body_lines.append("")
    body_lines.append(t("send_fees_label", lang))
    body_lines.extend(await send_fee_schedule_lines(base_ccy))
    body_lines.append("")
    body_lines.append(f"<b>{t('crypto.send.pick_coin_body', lang)}</b>")

    if not available:
        body_lines = [
            f"<b>{t('crypto.send.title', lang)}</b>",
            "",
            t("crypto.send.no_coins", lang),
        ]

    coin_buttons: list[tuple[str, str]] = [
        (c["symbol"], f"{_coin_emoji(c['symbol'])} {display_ticker(c['symbol'])}")
        for c in available
    ]
    per_page = 9
    total_pages = max(1, (len(coin_buttons) + per_page - 1) // per_page)
    page = _send_coin_page.get(uid, 1)
    page = max(1, min(page, total_pages))
    _send_coin_page[uid] = page

    # Сохраняем «прайс-лист» в state чтобы потом на следующих шагах не
    # пересчитывать.
    _send_state[uid] = {
        **(_send_state.get(uid, {})),
        "wallet_id": acc.id,
        "coins": {c["symbol"]: c for c in available},
        "ton_price": ton_price,
    }

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text="\n".join(body_lines),
        reply_markup=crypto_send_coins_keyboard(
            coin_buttons, page=page, total_pages=total_pages, lang=lang,
        ),
        parse_mode="HTML",
        disable_web_preview=True,
    )


async def _render_send_amount(
    *, bot, chat_id: int, uid: int, uname: str | None,
    insufficient: bool = False,
) -> None:
    state = _send_state.get(uid) or {}
    sym = state.get("symbol")
    if not sym:
        await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    coin = (state.get("coins") or {}).get(sym)
    if not coin:
        await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        base_ccy = user.base_currency.value if user.base_currency else "USD"

    bal_str = _format_coin_amount(coin["amount"])
    min_str = _format_coin_amount(coin["min_amt"])
    emoji = _coin_emoji_html(sym)
    disp_sym = display_ticker(sym)

    # Кэп комиссии — в базовой валюте юзера.
    fee_cap = await fmt_usd_in_base(SEND_FEE_CAP_USD, base_ccy)

    lines = [
        f"<b>{t('crypto.send.title', lang)}</b>",
        "",
        t("crypto.send.pick_amount_body_line_network", lang),
        "",
        t("crypto.send.pick_amount_body_line_balance", lang).format(
            emoji=emoji, amt=bal_str, sym=disp_sym,
        ),
        "",
        t("crypto.send.pick_amount_body_line_min", lang).format(
            emoji=emoji, amt=min_str, sym=disp_sym,
        ),
        "",
        # Сумма ещё не введена — показываем процент, а не конкретное число.
        t("crypto.send.fee_line_pct", lang).format(
            pct=_send_fee_pct_label(coin.get("fee_mode", "same")), cap=fee_cap,
        ),
        "",
    ]
    # Максимум для отправки = баланс − комиссия (если в той же монете) −
    # gas-резерв для TON. WalletV5 платит ~0.005 TON storage/forward за
    # каждый outgoing internal message; при main+fee leg батче нужно ~0.01
    # TON, иначе fee leg ляжет с computation error и комиссия НЕ дойдёт
    # до FEE_WALLET. Резервируем 0.02 TON для запаса.
    # Комиссия теперь процент от суммы: max такой, что A + fee(A) ≤ баланс.
    max_amt = _send_max_amount(coin, sym)
    max_str = _format_coin_amount(max_amt)
    enabled = max_amt >= coin["min_amt"]
    if insufficient or not enabled:
        lines.append(
            t("crypto.send.insufficient", lang).format(
                emoji=emoji, sym=disp_sym,
                min_amt=_format_coin_amount(coin["min_amt"] + (coin["fee_amt"] if coin["fee_sym"] == sym else Decimal("0"))),
            )
        )
    else:
        lines.append(t("crypto.send.enter_amount", lang))

    _pending_send_amount.add(uid)
    pending_state.mark(uid)
    _pending_send_addr.discard(uid)
    _pending_send_memo.discard(uid)

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text="\n".join(lines),
        reply_markup=crypto_send_amount_keyboard(
            max_amount=max_str, symbol=disp_sym, lang=lang, enabled=enabled,
        ),
        parse_mode="HTML",
        disable_web_preview=True,
    )


def _short_addr(addr: str) -> str:
    if not addr:
        return "..."
    if len(addr) <= 12:
        return addr
    return f"{addr[:5]}…{addr[-4:]}"


async def _render_send_recents(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        recents = await ledger.list_recent_recipients(db, user.id, limit=5)
    _book_recents_cache[uid] = recents
    _pending_send_addr.discard(uid)
    if recents:
        text = t("crypto.send.recents_title", lang)
    else:
        text = t("crypto.send.recents_empty", lang)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text,
        reply_markup=crypto_send_addr_recents_keyboard(recents, lang),
        parse_mode="HTML", disable_web_preview=True,
    )


async def _render_send_book(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        items = await ledger.list_address_book(db, user.id)
    _pending_send_addr.discard(uid)
    text = (
        t("crypto.send.book_title", lang) if items
        else t("crypto.send.book_empty", lang)
    )
    has_room = len(items) < 8
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text,
        reply_markup=crypto_send_addr_book_keyboard(
            items, lang, has_room=has_room,
        ),
        parse_mode="HTML", disable_web_preview=True,
    )


async def _render_send_own(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    state = _send_state.get(uid) or {}
    current_wallet_id = state.get("wallet_id")
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        accounts = await ledger.get_active_accounts_by_type(
            db, user.id, AccountType.TON_WALLET,
        )
    _pending_send_addr.discard(uid)
    candidates = [
        a for a in accounts
        if a.id != current_wallet_id
        and getattr(a, "topic_id", None)
        and (a.external_ref or "").strip()
        and (getattr(a, "encrypted_secret", None) or b"")
    ]
    # Lazy-probe: топик мог быть удалён пока бот был оффлайн
    # (forum_topic_deleted эвент не пришёл). Шлём typing-indicator
    # в каждый thread параллельно — если упало с "message thread not
    # found" / "TOPIC_DELETED" → деактивируем аккаунт.
    if candidates:
        from aiogram.exceptions import TelegramBadRequest as _TBR
        async def _probe(acc):
            try:
                await bot.send_chat_action(
                    chat_id=chat_id, action="typing",
                    message_thread_id=acc.topic_id,
                )
                return acc, True
            except _TBR as exc:
                msg = str(exc).lower()
                # Telegram возвращает разные варианты, ловим общие.
                if any(s in msg for s in (
                    "thread not found", "topic_deleted",
                    "message thread not found", "topic_closed",
                )):
                    return acc, False
                # Прочие 400 (rate limit, чат permissions) — оставляем как есть.
                return acc, True
            except Exception:
                return acc, True
        import asyncio as _aio
        probe_results = await _aio.gather(*[_probe(a) for a in candidates])
        dead_ids = [a.id for a, ok in probe_results if not ok]
        if dead_ids:
            async with SessionLocal() as db:
                rows = (await db.execute(
                    select(Account).where(Account.id.in_(dead_ids))
                )).scalars().all()
                for acc in rows:
                    acc.is_active = False
                    acc.topic_id = None
                await db.commit()
        others = [a for a, ok in probe_results if ok]
    else:
        others = candidates
    # Прячем кошельки с НУЛЕВЫМ балансом (TON + жетоны) — пустышки только
    # засоряют выбор. Балансы тянем параллельно (в основном из кэша/лайтсервера);
    # при сбое запроса кошелёк НЕ прячем (fail-open), чтобы временный флап сети
    # не «потерял» реальный кошелёк.
    if others:
        import asyncio as _aio_bal

        async def _has_funds(acc):
            try:
                coins, _ = await _fetch_wallet_coins(acc)
                total = sum((c.get("amount") or Decimal(0)) for c in coins)
                return acc, total > 0
            except Exception:
                return acc, True
        bal_results = await _aio_bal.gather(*[_has_funds(a) for a in others])
        others = [a for a, ok in bal_results if ok]
    text = (
        t("crypto.send.own_title", lang) if others
        else t("crypto.send.own_empty", lang)
    )
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text,
        reply_markup=crypto_send_addr_own_keyboard(
            others, current_wallet_id, lang,
        ),
        parse_mode="HTML", disable_web_preview=True,
    )


async def _pick_addr_from_callback(
    *, bot, chat_id: int, uid: int, uname: str | None, action: str,
) -> None:
    """Подставляет выбранный адрес в send_state и идёт в confirm."""
    prefix, raw = action.split(":", 1)
    addr: str | None = None
    if prefix == "send_pick_recent":
        try:
            idx = int(raw)
        except ValueError:
            return
        cache = _book_recents_cache.get(uid) or []
        if 0 <= idx < len(cache):
            addr = cache[idx]
    elif prefix == "send_pick_book":
        try:
            entry_id = int(raw)
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            entry = await ledger.get_address_book_entry(db, entry_id, user.id)
        if entry is not None:
            addr = entry.address
    elif prefix == "send_pick_own":
        try:
            acc_id = int(raw)
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            acc = await ledger.get_account_by_id(db, user.id, acc_id)
        if acc is not None:
            addr = acc.external_ref
    if not addr:
        return
    st = _send_state.get(uid) or {}
    st["address"] = addr
    _send_state[uid] = st
    _pending_send_addr.discard(uid)
    await _render_send_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)


async def _render_send_addr(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    state = _send_state.get(uid) or {}
    sym = state.get("symbol")
    amount = state.get("amount")
    coin = (state.get("coins") or {}).get(sym) if sym else None
    if not sym or amount is None or not coin:
        await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
    amt_str = _format_coin_amount(amount)
    fee_str = _format_coin_amount(coin["fee_amt"])
    emoji = _coin_emoji_html(sym)
    fee_emoji = _coin_emoji_html(coin["fee_sym"])
    lines = [
        f"<b>{t('crypto.send.title', lang)}</b>",
        "",
        t("crypto.send.pick_amount_body_line_network", lang),
        "",
        t("crypto.send.amount_line", lang).format(emoji=emoji, amt=amt_str, sym=display_ticker(sym)),
        t("crypto.send.pick_amount_body_line_fee", lang).format(
            emoji=fee_emoji, amt=fee_str, sym=display_ticker(coin["fee_sym"]),
        ),
        "",
        t("crypto.send.enter_addr", lang),
    ]
    _pending_send_amount.discard(uid)
    _pending_send_addr.add(uid)
    pending_state.mark(uid)
    _pending_send_memo.discard(uid)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text="\n".join(lines),
        reply_markup=crypto_send_addr_keyboard(lang=lang),
        parse_mode="HTML",
        disable_web_preview=True,
    )


async def _render_send_confirm(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    state = _send_state.get(uid) or {}
    sym = state.get("symbol")
    amount = state.get("amount")
    address = state.get("address")
    coin = (state.get("coins") or {}).get(sym) if sym else None
    if not all([sym, amount, address, coin]):
        await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"

    amt_str = _format_coin_amount(amount)
    fee_str = _format_coin_amount(coin["fee_amt"])
    emoji = _coin_emoji_html(sym)
    fee_emoji = _coin_emoji_html(coin["fee_sym"])
    short_addr = _shorten(address)
    tonviewer = f"https://tonviewer.com/{address}"
    lines = [
        f"<b>{t('crypto.send.title', lang)}</b>",
        "",
        t("crypto.send.pick_amount_body_line_network", lang),
        "",
        t("crypto.send.amount_line", lang).format(emoji=emoji, amt=amt_str, sym=display_ticker(sym)),
        t("crypto.send.pick_amount_body_line_fee", lang).format(
            emoji=fee_emoji, amt=fee_str, sym=display_ticker(coin["fee_sym"]),
        ),
        "",
        t("crypto.send.addr_line", lang).format(
            url=tonviewer, short=html.escape(short_addr),
        ),
    ]
    memo = state.get("memo")
    if memo:
        lines.append("")
        lines.append(t("crypto.send.memo_line", lang).format(memo=html.escape(memo)))
    lines.append("")
    lines.append(t("crypto.send.confirm_title", lang))

    _pending_send_amount.discard(uid)
    _pending_send_addr.discard(uid)
    _pending_send_memo.discard(uid)

    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text="\n".join(lines),
        reply_markup=crypto_send_confirm_keyboard(lang=lang),
        parse_mode="HTML",
        disable_web_preview=True,
    )


async def _render_send_memo(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
    _pending_send_amount.discard(uid)
    _pending_send_addr.discard(uid)
    _pending_send_memo.add(uid)
    pending_state.mark(uid)
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=f"<b>{t('crypto.send.memo_title', lang)}</b>\n\n{t('crypto.send.memo_body', lang)}",
        reply_markup=crypto_send_memo_keyboard(lang=lang),
        parse_mode="HTML",
        disable_web_preview=True,
    )


async def _render_send_processing(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    state = _send_state.get(uid) or {}
    sym = state.get("symbol")
    amount = state.get("amount")
    address = state.get("address")
    if not all([sym, amount, address]):
        await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        book = await ledger.list_address_book(db, user.id)
    in_book = any(e.address == address for e in book)
    has_room = len(book) < 8
    _last_send_recipient[uid] = address
    short_addr = _shorten(address)
    tonviewer = f"https://tonviewer.com/{address}"
    text = (
        f"<b>{t('crypto.send.title_progress', lang)}</b>\n\n"
        + t("crypto.send.processing_body_html", lang).format(
            emoji=_coin_emoji_html(sym), amt=_format_coin_amount(amount),
            sym=display_ticker(sym), url=tonviewer, short=html.escape(short_addr),
        )
    )
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text,
        reply_markup=crypto_send_processing_keyboard(
            lang=lang, add_book_btn=(not in_book and has_room),
        ),
        parse_mode="HTML",
        disable_web_preview=True,
    )


async def _send_to_account_thread(
    *, bot, uid: int, account, text: str,
    parse_mode: str = "HTML",
    disable_web_page_preview: bool = True,
    reply_markup=None,
) -> None:
    """
    Шлёт сервисное сообщение по конкретному кошельку в его топик
    (если привязка есть) либо в корень. На случай удалённого/закрытого
    топика — фоллбэк в корень.
    """
    send_kwargs: dict = dict(
        chat_id=uid, text=text, parse_mode=parse_mode,
        disable_web_page_preview=disable_web_page_preview,
    )
    if reply_markup is not None:
        send_kwargs["reply_markup"] = reply_markup
    tid = getattr(account, "topic_id", None)
    if tid:
        try:
            await bot.send_message(message_thread_id=tid, **send_kwargs)
            return
        except Exception:
            pass
    await bot.send_message(**send_kwargs)


async def _execute_send(
    *, bot, uid: int, uname: str | None,
) -> None:
    """Serialize sends per user. Two rapid taps on "confirm" spawn two
    _execute_send tasks; without this both read the same _send_state before
    either clears it (finally below) and the transfer fires twice. The lock
    makes the second task see the already-cleared state and abort."""
    async with keyed_lock(f"send:{uid}"):
        await _execute_send_inner(bot=bot, uid=uid, uname=uname)


async def _execute_send_inner(
    *, bot, uid: int, uname: str | None,
) -> None:
    """
    Реальная отправка средств. Сейчас — заглушка: ждём 5 секунд и шлём
    в чат уведомление об успешном завершении с фейковой ссылкой. Логика
    подписи через сохранённый seed + tonutils — TODO следующего коммита.
    """
    import logging as _lg
    log_ = _lg.getLogger(__name__)
    state = _send_state.get(uid) or {}
    sym = state.get("symbol")
    amount = state.get("amount")
    address = state.get("address")
    log_.info(
        "send execute start uid=%s sym=%s amount=%s address=%s",
        uid, sym, amount, address,
    )
    if not all([sym, amount, address]):
        log_.warning("send execute: missing state, aborting")
        return
    memo = state.get("memo")
    wallet_id = state.get("wallet_id")
    try:
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            account = await ledger.get_account_by_id(db, user.id, wallet_id) if wallet_id else None
        if not account or not account.encrypted_secret:
            raise RuntimeError("Кошелёк без сохранённого seed — отправка невозможна.")
        seed_phrase = _cipher.decrypt(account.encrypted_secret)

        # Комиссия — fee_amt в валюте fee_sym (либо sym, либо TON). При
        # fee_sym=TON и жетон-переводе fee leg уйдёт TON-builder'ом в одном
        # mixed-currency batch'е (см. send_service.execute_transfer).
        coin = (state.get("coins") or {}).get(sym) or {}
        fee_amount = coin.get("fee_amt") or Decimal("0")
        fee_symbol = coin.get("fee_sym") or sym
        log_.info(
            "send fee plan: sym=%s amount=%s fee_amt=%s fee_sym=%s",
            sym, amount, fee_amount, fee_symbol,
        )

        from app.services.send_service import execute_transfer, SendError
        # Регистрируем оптимистичное списание ДО фактической отправки, чтобы
        # юзер сразу видел уменьшенный баланс (запрос может занять 5-15 сек
        # из-за gasless API, а юзер обычно сразу жмёт «Кошелёк»).
        sym_up = sym.upper()
        # В total_out учитываем комиссию только если она в той же валюте
        # что и сам перевод (иначе она спишется отдельно с TON-баланса).
        total_out = amount + (
            fee_amount if (fee_symbol == sym and fee_amount) else Decimal("0")
        )
        try:
            baseline_coins, _ = await _fetch_wallet_coins(account)
            baseline_map = {c["symbol"].upper(): c["amount"] for c in baseline_coins}
        except Exception:
            baseline_map = {}
        baseline = baseline_map.get(sym_up, Decimal("0"))
        _add_pending_outgoing(account.id, sym_up, total_out, baseline)
        log_.info(
            "send: pending registered acc=%s sym=%s out=%s baseline=%s",
            account.id, sym_up, total_out, baseline,
        )
        try:
            tx_hash = await execute_transfer(
                seed_phrase=seed_phrase,
                from_address=account.external_ref,
                to_address=address,
                symbol=sym,
                amount=amount,
                memo=memo,
                fee_amount=fee_amount,
                fee_symbol=fee_symbol,
                jetton_master=coin.get("master_address") or None,
                jetton_decimals=coin.get("decimals"),
            )
        except SendError as exc:
            log_.warning("send refused: %s", exc)
            # Откат оптимистичного списания — реально ничего не ушло.
            _rollback_pending_outgoing(account.id, sym_up, total_out)
            await _send_to_account_thread(
                bot=bot, uid=uid, account=account,
                text=f"❌ {html.escape(str(exc))}",
            )
            return

        tonviewer = (
            f"https://tonviewer.com/transaction/{tx_hash}"
            if tx_hash else f"https://tonviewer.com/{account.external_ref}"
        )
        text = t("crypto.send.done_notify_html", lang).format(
            url=tonviewer, amt=_format_coin_amount(amount), sym=display_ticker(sym), base="",
        )
        await _send_to_account_thread(
            bot=bot, uid=uid, account=account, text=text,
            disable_web_page_preview=True,
            reply_markup=crypto_send_processing_keyboard(lang=lang),
        )
        log_.info("send execute done uid=%s tx=%s pending=%s", uid, tx_hash, total_out)

        # Referral accrual: 30% от сервисной комиссии send'а — рефоводу.
        # Делаем после успешной отправки, чтобы не начислить при rollback.
        if fee_amount and fee_amount > 0:
            try:
                from app.services import referral_service, fee_ledger_service
                _ton_price = await ton_service.ton_price_usd()
                # Учёт дохода: комиссия отправки (вся, не только реф-доля).
                _fee_usd = referral_service._to_usd(
                    Decimal(fee_amount), fee_symbol or sym, _ton_price,
                )
                await fee_ledger_service.income("send", _fee_usd, note=(fee_symbol or sym))
                async with SessionLocal() as _db_ref:
                    _user_for_ref = await ledger.ensure_user(_db_ref, uid, uname)
                    if _user_for_ref.referred_by_user_id:
                        await referral_service.accrue_send_fee(
                            _db_ref, _user_for_ref,
                            fee_amount=Decimal(fee_amount),
                            fee_currency=fee_symbol or sym,
                            ton_price_usd=_ton_price,
                            bot=bot,
                        )
            except Exception:
                log_.exception("referral accrue failed (non-fatal)")
    except Exception as exc:
        log_.exception("send execute failed: %s", exc)
        # Тоже откатываем pending — если pending был зарегистрирован,
        # переменные ниже могут не быть определены, поэтому пробуем.
        try:
            _rollback_pending_outgoing(account.id, sym_up, total_out)
        except Exception:
            pass
        try:
            await _send_to_account_thread(
                bot=bot, uid=uid, account=account,
                text=f"❌ {html.escape(str(exc))}",
            )
        except Exception:
            pass
    finally:
        _send_state.pop(uid, None)


async def _render_crypto_reorder(
    *,
    bot: Bot,
    chat_id: int,
    panel_user_id: int,
    telegram_id: int,
    username: str | None,
) -> None:
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, telegram_id, username)
        lang = getattr(user, "language", "ru") or "ru"
        accounts = await ledger.get_active_accounts_by_type(
            db, user.id, AccountType.TON_WALLET,
        )
    wallets: list[tuple[int, str]] = [
        (acc.id, _shorten(acc.external_ref)) for acc in accounts
    ]
    selected_id = _pending_reorder_pick.get(panel_user_id)
    text = (
        f"<b>{t('crypto.reorder.title', lang)}</b>\n\n"
        f"{t('crypto.reorder.subtitle', lang)}"
    )
    await push_text_panel(
        bot=bot,
        chat_id=chat_id,
        user_id=panel_user_id,
        text=text,
        reply_markup=crypto_reorder_keyboard(
            wallets, lang=lang, selected_account_id=selected_id,
        ),
        parse_mode="HTML",
        disable_web_preview=True,
    )


async def _render_crypto_wallet_view(
    *,
    bot: Bot,
    chat_id: int,
    panel_user_id: int,
    telegram_id: int,
    username: str | None,
) -> None:
    await render_crypto_main(
        bot=bot,
        chat_id=chat_id,
        panel_user_id=panel_user_id,
        telegram_id=telegram_id,
        username=username,
    )

def _format_pct(current: Decimal, past: Decimal | None) -> str:
    """
    Returns ' (+5.20%)' / ' (-3.10%)' / '' depending on past availability.
    Empty string when no past data exists or past is zero (avoid div-by-zero).
    """
    if past is None or past <= 0 or current is None:
        return ""
    diff = current - past
    pct = (diff / past) * Decimal("100")
    sign = "+" if pct >= 0 else ""
    return f" ({sign}{pct:.2f}%)"


async def _save_profile_snapshot_if_due(
    db,
    user_id: int,
    *,
    total_usd: Decimal,
    total_uah: Decimal,
    mono_usd: Decimal,
    ton_usd: Decimal,
    gifts_usd: Decimal,
) -> None:
    """Insert a daily profile snapshot if today's hasn't been recorded yet."""
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    existing = (
        await db.execute(
            select(ProfileSnapshot.id)
            .where(
                and_(
                    ProfileSnapshot.user_id == user_id,
                    ProfileSnapshot.snapshot_at >= today_start,
                )
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing:
        return
    db.add(
        ProfileSnapshot(
            user_id=user_id,
            snapshot_at=datetime.utcnow(),
            total_usd=total_usd,
            total_uah=total_uah,
            mono_usd=mono_usd,
            ton_usd=ton_usd,
            gifts_usd=gifts_usd,
        )
    )
    try:
        await db.commit()
    except Exception:
        pass


async def _historic_profile_snapshot(
    db, user_id: int, period: str
) -> ProfileSnapshot | None:
    """
    Returns the snapshot closest to (now − period_days). Looks for any snapshot
    in the window [target − tolerance, target + tolerance]; tolerance scales with
    the period so weekly views match within ±2 days, yearly within ±15.
    """
    days = _PERIOD_DAYS.get(period, 7)
    target = datetime.utcnow() - timedelta(days=days)
    tolerance = max(2, days // 10)
    earliest = target - timedelta(days=tolerance)
    latest = target + timedelta(days=tolerance)
    return (
        await db.execute(
            select(ProfileSnapshot)
            .where(
                and_(
                    ProfileSnapshot.user_id == user_id,
                    ProfileSnapshot.snapshot_at >= earliest,
                    ProfileSnapshot.snapshot_at <= latest,
                )
            )
            .order_by(ProfileSnapshot.snapshot_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _profile_caption(
    *,
    total_uah: Decimal,
    total_usd: Decimal,
    ton_total_usd: Decimal,
    ton_lines: list[tuple[str, Decimal]],          # (label, total_usd)
    delta_total: str = "",
    delta_ton: str = "",
    lang: str = "ru",
) -> str:
    from app.i18n import t as _t

    lines: list[str] = []
    # Header — drop the bare "Total balance" word, keep emoji + numbers + delta
    # so the line stays compact across languages.
    lines.append(f"<b>🏆 {total_uah:.2f} UAH / {total_usd:.2f} USD{delta_total}</b>")

    if ton_lines:
        lines.append("")
        crypto_title = _t("profile.crypto", lang).replace("💎 ", "")
        lines.append(f"<b>💎 {crypto_title}: {ton_total_usd:.2f} USD{delta_ton}</b>")
        body = [
            f"TON ({html.escape(label)}): {usd:.2f} USD"
            for label, usd in ton_lines
        ]
        lines.append(f"<blockquote expandable>{chr(10).join(body)}</blockquote>")

    return "\n".join(lines)


def _format_custom_profile_text(raw: str) -> str:
    lines = []
    quote_pattern = re.compile(r'"([^"]+)"')
    for src_line in raw.splitlines():
        line = src_line.strip()
        if not line:
            lines.append("")
            continue
        if line.endswith(":"):
            lines.append(html.escape(line))
            continue

        parts = []
        last = 0
        for match in quote_pattern.finditer(line):
            start, end = match.span()
            outside = line[last:start].strip()
            if outside:
                parts.append(f"<b>{html.escape(outside)}</b>")
            quoted = match.group(1).strip()
            if quoted:
                parts.append(f"<blockquote expandable>{html.escape(quoted)}</blockquote>")
            last = end
        tail = line[last:].strip()
        if tail:
            parts.append(f"<b>{html.escape(tail)}</b>")
        if parts:
            lines.append("\n".join(parts))
        else:
            lines.append(f"<b>{html.escape(line)}</b>")
    return "\n".join(lines)


async def render_profile(
    *,
    bot: Bot,
    chat_id: int,
    panel_user_id: int,
    telegram_id: int,
    username: str | None,
    period: str,
) -> None:
    if period not in {"week", "month", "year"}:
        period = "week"
    now = time()
    async with SessionLocal() as db:
        try:
            user = await ledger.ensure_user(db, telegram_id, username)
        except Exception:
            from app.i18n import t as _t
            await bot.send_message(chat_id, _t("error_load_profile", "ru"))
            return

        cached = _profile_snapshot_cache.get(user.id)
        if cached and (now - cached["at"]) < BALANCE_CACHE_TTL_SECONDS:
            total_uah = cached["total_uah"]
            total_usd = cached["total_usd"]
            ton_total_usd = cached["ton_total_usd"]
            ton_lines = cached["ton_lines"]
        else:
            # Profile total = sum of all TON wallet balances.
            try:
                rate = await fx_service.latest_uah_per_usd(db)
                ton_accounts = await ledger.get_active_accounts_by_type(
                    db, user.id, AccountType.TON_WALLET
                )

                async def _fetch_ton_one(acc):
                    """Returns (account, balance_in_ton, jettons_usd)."""
                    bal_task = ton_service.get_live_balance_ton(acc)
                    jet_task = ton_service.get_jetton_balances_usd(acc)
                    bal, (_, jet_usd) = await asyncio.gather(bal_task, jet_task)
                    return acc, bal, jet_usd

                ton_results, ton_price = await asyncio.gather(
                    asyncio.gather(*[_fetch_ton_one(a) for a in ton_accounts]),
                    ton_service.ton_price_usd(),
                )

                uah = Decimal("0")
                usd = Decimal("0")

                ton_lines: list[tuple[str, Decimal]] = []
                ton_total_usd = Decimal("0")
                for acc, ton_bal, jet_usd in ton_results:
                    ton_native_usd = Decimal("0")
                    if ton_bal is not None and ton_price is not None:
                        ton_native_usd = ton_bal * ton_price
                    wallet_usd = ton_native_usd + (jet_usd or Decimal("0"))
                    usd += wallet_usd
                    ton_total_usd += wallet_usd
                    label = _ton_display_label(acc)
                    ton_lines.append((label, wallet_usd))

                total_uah = uah + (usd * rate)
                total_usd = usd + (uah / rate if rate else Decimal("0"))

                _profile_snapshot_cache[user.id] = {
                    "at": now,
                    "total_uah": total_uah,
                    "total_usd": total_usd,
                    "ton_total_usd": ton_total_usd,
                    "ton_lines": ton_lines,
                }
                # Persist daily aggregate so future profile views can show
                # period-over-period deltas.
                await _save_profile_snapshot_if_due(
                    db, user.id,
                    total_usd=total_usd,
                    total_uah=total_uah,
                    mono_usd=Decimal("0"),  # legacy column kept for back-compat
                    ton_usd=ton_total_usd,
                    gifts_usd=Decimal("0"),  # legacy column kept for back-compat
                )
            except Exception:
                from app.i18n import t as _t
                await bot.send_message(chat_id, _t("error_balance_data", "ru"))
                return

        # Compute period-over-period deltas vs the snapshot from N days ago.
        delta_total = delta_ton = ""
        async with SessionLocal() as delta_db:
            past = await _historic_profile_snapshot(delta_db, user.id, period)
        if past:
            delta_total = _format_pct(total_usd, Decimal(past.total_usd or 0))
            delta_ton = _format_pct(ton_total_usd, Decimal(past.ton_usd or 0))

        user_lang = getattr(user, "language", "ru") or "ru"
        _profile_view_by_user[panel_user_id] = "analytics"
        caption = _profile_caption(
            total_uah=total_uah,
            total_usd=total_usd,
            ton_total_usd=ton_total_usd,
            ton_lines=ton_lines,
            delta_total=delta_total,
            delta_ton=delta_ton,
            lang=user_lang,
        )

        custom_text = _custom_profile_text.get(user.id)
        if custom_text:
            await push_text_panel(
                bot=bot,
                chat_id=chat_id,
                user_id=panel_user_id,
                text=_format_custom_profile_text(custom_text),
                reply_markup=profile_period_keyboard(
                    selected_period=period, lang=user_lang, selected_view="analytics"
                ),
                parse_mode="HTML",
            )
            return

        chart_path = None
        try:
            user_ccy = user.base_currency.value if user.base_currency else "USD"
            chart_path = await report_service.generate_profile_chart(
                db, user.id, period=period, lang=user_lang, currency_code=user_ccy,
            )
        except Exception:
            chart_path = None

    if chart_path:
        await push_photo_panel(
            bot=bot,
            chat_id=chat_id,
            user_id=panel_user_id,
            photo_path=str(chart_path),
            caption=caption,
            reply_markup=profile_period_keyboard(
                selected_period=period, lang=user_lang, selected_view="analytics"
            ),
            parse_mode="HTML",
        )
        return

    await push_text_panel(
        bot=bot,
        chat_id=chat_id,
        user_id=panel_user_id,
        text=caption,
        reply_markup=profile_period_keyboard(
            selected_period=period, lang=user_lang, selected_view="analytics"
        ),
        parse_mode="HTML",
    )


@router.message(Command("profile"))
async def profile_command(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    from app.bot.handlers.transactions import _render_profile_view
    await _render_profile_view(
        bot=message.bot,
        chat_id=message.chat.id,
        uid=message.from_user.id,
        uname=message.from_user.username,
        mode="balance",
        period="7d",
    )


@router.message(Command("profile_text_next"))
async def profile_text_next(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, message.from_user.id, message.from_user.username)
        lang = getattr(user, "language", "ru") or "ru"
    _pending_profile_text_update.add(message.from_user.id)
    pending_state.mark(message.from_user.id)
    await push_text_panel(
        bot=message.bot,
        chat_id=message.chat.id,
        user_id=message.from_user.id,
        text=t("profile.custom_text_prompt", lang),
        reply_markup=profile_period_keyboard(
            selected_period="week", lang=lang, selected_view="analytics"
        ),
        parse_mode=None,
    )


@router.message(lambda m: bool(m.from_user and m.from_user.id in _pending_profile_text_update and m.text))
async def profile_custom_text_input(message: Message) -> None:
    from app.bot import pending_state as _ps
    if message.from_user and not _ps.fresh(message.from_user.id):
        _pending_profile_text_update.discard(message.from_user.id)
        _ps.clear(message.from_user.id)
        return
    if not message.from_user or not message.text or not message.bot:
        return
    if message.from_user.id not in _pending_profile_text_update:
        return

    _pending_profile_text_update.discard(message.from_user.id)
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, message.from_user.id, message.from_user.username)
        _custom_profile_text[user.id] = message.text
        _profile_snapshot_cache.pop(user.id, None)

    await render_profile(
        bot=message.bot,
        chat_id=message.chat.id,
        panel_user_id=message.from_user.id,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        period="week",
    )


@router.callback_query(F.data.startswith("profile:"))
async def profile_period_selected(callback: CallbackQuery) -> None:
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return
    
    parts = callback.data.split(":", 1)
    action = parts[1]

    if action.startswith("mode:") or action.startswith("period:"):
        # Формат: profile:mode:<mode>:<period> или profile:period:<mode>:<period>
        try:
            _kind, a, b = action.split(":", 2)
        except ValueError:
            try:
                ack(callback)
            except TelegramBadRequest:
                pass
            return
        mode = a if action.startswith("mode:") else a
        # При period: первое — текущий mode, второе — новый period (см. keyboard).
        # При mode:   первое — новый mode,    второе — текущий period.
        if action.startswith("period:"):
            mode, period = a, b
        else:
            mode, period = a, b
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        from app.bot.handlers.transactions import _render_profile_view
        await _render_profile_view(
            bot=callback.bot, chat_id=callback.message.chat.id,
            uid=callback.from_user.id, uname=callback.from_user.username,
            mode=mode, period=period,
        )
        return

    if action.startswith("view:"):
        selected = action.split(":", 1)[1]
        if selected == "crypto":
            try:
                ack(callback)
            except TelegramBadRequest:
                pass
            await _render_crypto_wallet_view(
                bot=callback.bot,
                chat_id=callback.message.chat.id,
                panel_user_id=callback.from_user.id,
                telegram_id=callback.from_user.id,
                username=callback.from_user.username,
            )
            return
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_profile(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            panel_user_id=callback.from_user.id,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            period="week",
        )
        return

    if action == "crypto_import_seed":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, callback.from_user.id, callback.from_user.username)
            lang = getattr(user, "language", "ru") or "ru"
        _pending_crypto_seed_import.add(callback.from_user.id)
        pending_state.mark(callback.from_user.id)
        _pending_crypto_create_addr.pop(callback.from_user.id, None)
        ack(callback)
        await push_text_panel(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            user_id=callback.from_user.id,
            text=t("profile.crypto.import_prompt", lang),
            reply_markup=profile_crypto_keyboard(lang),
            parse_mode="HTML",
        )
        return

    if action == "crypto_create_wallet":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, callback.from_user.id, callback.from_user.username)
            lang = getattr(user, "language", "ru") or "ru"
        seed = _generate_seed_phrase(24)
        _pending_crypto_create_addr[callback.from_user.id] = seed
        pending_state.mark(callback.from_user.id)
        _pending_crypto_seed_import.discard(callback.from_user.id)
        ack(callback)
        await push_text_panel(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            user_id=callback.from_user.id,
            text=t("profile.crypto.create_text", lang, seed=seed),
            reply_markup=profile_crypto_keyboard(lang),
            parse_mode="HTML",
        )
        return

    if action == "crypto_refresh":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_crypto_wallet_view(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            panel_user_id=callback.from_user.id,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
        )
        return
    
    if action == "refresh":
        # Принудительное обновление профиля — сбрасываем кэш баланса.
        from app.i18n import get_user_lang as _gl, t as _t
        async with SessionLocal() as _db:
            _lang = await _gl(_db, callback.from_user.id)
        # Throttle: 15с между ручными обновлениями, чтобы не ловить 429 у TonAPI.
        _now = time()
        _last = _profile_refresh_last.get(callback.from_user.id, 0.0)
        if _now - _last < PROFILE_REFRESH_COOLDOWN_SECONDS:
            wait = int(PROFILE_REFRESH_COOLDOWN_SECONDS - (_now - _last))
            try:
                await callback.answer(
                    _t("profile_refresh_wait", _lang).format(wait=wait),
                    show_alert=False,
                )
            except TelegramBadRequest:
                pass
            return
        _profile_refresh_last[callback.from_user.id] = _now
        try:
            await callback.answer(_t("profile.refresh_toast", _lang))
        except TelegramBadRequest:
            pass

        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, callback.from_user.id, callback.from_user.username)
            _profile_snapshot_cache.pop(user.id, None)
        period = "week"
    else:
        period = action
        try:
            ack(callback)
        except TelegramBadRequest:
            pass

    await render_profile(
        bot=callback.bot,
        chat_id=callback.message.chat.id,
        panel_user_id=callback.from_user.id,
        telegram_id=callback.from_user.id,
        username=callback.from_user.username,
        period=period,
    )


# ---------------------------------------------------------------------------
# Crypto main screen callbacks
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("crypto:"))
async def crypto_callback(callback: CallbackQuery) -> None:
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return

    action = callback.data.split(":", 1)[1]
    uid = callback.from_user.id
    bot = callback.bot
    chat_id = callback.message.chat.id
    uname = callback.from_user.username

    if action == "noop":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        return

    if action.startswith("open_wallet:"):
        # Из уведомления о пополнении — переключаемся на нужный кошелёк
        # и шлём НОВОЕ сообщение (force_new=True), чтобы сообщение про
        # деп не пропало с заменой панели на кошелёк.
        try:
            acc_id = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            accounts = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )
        for i, acc in enumerate(accounts):
            if acc.id == acc_id:
                _current_wallet_idx[uid] = i
                break
        _current_coin_page[uid] = 1
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname, force_new=True,
        )
        return

    if action == "fav":
        from app.bot.panel import get_current_thread_id
        thread_id = get_current_thread_id()
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            accounts = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )
            if not accounts:
                try:
                    ack(callback)
                except TelegramBadRequest:
                    pass
                return
            # В топике кошелёк определяется привязкой topic_id, а НЕ
            # _current_wallet_idx (он глобальный на юзера). Иначе при
            # клике из топика A flag ставится на кошелёк топика B.
            target = None
            if thread_id:
                bound = await ledger.get_account_by_topic(db, user.id, thread_id)
                if bound is not None:
                    target = next((a for a in accounts if a.id == bound.id), None)
            if target is None:
                idx = max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
                target = accounts[idx]
            # Всегда нормализуем состояние: выбранный → primary, остальные →
            # false. Раньше при target.is_favorite=True был ранний return,
            # но из-за старых дубликатов несколько кошельков могли иметь
            # is_favorite=True — клик по уже-primary НЕ снимал флаг у
            # остальных. Теперь каждый клик гарантирует инвариант
            # «ровно один основной».
            changed = False
            for acc in accounts:
                want = (acc.id == target.id)
                if bool(acc.is_favorite) != want:
                    acc.is_favorite = want
                    changed = True
            if changed:
                await db.commit()
        toast_key = "crypto.fav.set" if changed else "crypto.fav.already"
        try:
            await callback.answer(t(toast_key, lang))
        except TelegramBadRequest:
            pass
        # Перерисовываем экран настроек, чтобы кнопка «⭐️ Сделать
        # основным» сразу превратилась в «⭐️ Основной» с зелёным фоном.
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            wallets = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )
            # Тот же thread-aware lookup, что и при выборе target выше.
            current_wallet = None
            if thread_id and wallets:
                bound2 = await ledger.get_account_by_topic(db, user.id, thread_id)
                if bound2 is not None:
                    current_wallet = next(
                        (w for w in wallets if w.id == bound2.id), None,
                    )
            if current_wallet is None and wallets:
                idx = max(0, min(_current_wallet_idx.get(uid, 0), len(wallets) - 1))
                current_wallet = wallets[idx]
        is_primary = bool(current_wallet.is_favorite) if current_wallet else False
        mode = _balance_display_mode.get(uid, "all")
        mode_label = t(
            "crypto.display.min1usd_short" if mode == "min1usd" else "crypto.display.all_short",
            lang,
        )
        text = (
            f"<b>{t('crypto.settings_title', lang)}</b>\n\n"
            + t("crypto.display_status", lang, mode=mode_label)
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=crypto_settings_keyboard(
                lang, has_wallet=bool(wallets), is_primary=is_primary,
            ),
            parse_mode="HTML",
        )
        return

    if action == "reorder":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        _pending_reorder_pick.pop(uid, None)
        await _render_crypto_reorder(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return

    if action.startswith("reorder_addr:"):
        try:
            acc_id = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        prev = _pending_reorder_pick.get(uid)
        if prev is not None and prev != acc_id:
            # Уже что-то выбрано → второй тап на адрес заменяет выбор, не свапает.
            pass
        _pending_reorder_pick[uid] = acc_id
        try:
            await callback.answer(t("crypto.reorder.pick_num", lang), show_alert=False)
        except TelegramBadRequest:
            pass
        await _render_crypto_reorder(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return

    if action.startswith("reorder_num:"):
        try:
            target_pos = int(action.split(":", 1)[1])
        except ValueError:
            return
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            accounts = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )
            selected_id = _pending_reorder_pick.get(uid)
            if selected_id is None:
                # Без выбранного адреса тап на номер ничего не делает — это
                # запрошенный UX: свап стартует только с адреса.
                try:
                    ack(callback)
                except TelegramBadRequest:
                    pass
                return
            # Работаем с ВИДИМЫМ порядком (как отдаёт get_active_accounts_by_type).
            # Берём список, вынимаем выбранный кошелёк, вставляем в target_pos-1,
            # затем переписываем sort_order 1..N всем подряд. Это переживает
            # ситуацию, когда у части аккаунтов sort_order=0 после миграции.
            current = list(accounts)
            src = next((a for a in current if a.id == selected_id), None)
            if src is None:
                _pending_reorder_pick.pop(uid, None)
                return
            current.remove(src)
            target_pos = max(1, min(target_pos, len(current) + 1))
            current.insert(target_pos - 1, src)
            for new_pos, acc in enumerate(current, start=1):
                acc.sort_order = new_pos
            await db.commit()
            _pending_reorder_pick.pop(uid, None)
            # После переупорядочивания — обновляем индекс «текущего» кошелька,
            # чтобы основная панель не показала чужой при выходе из reorder.
            for i, acc in enumerate(current):
                if acc.id == src.id:
                    _current_wallet_idx[uid] = i
                    break
        try:
            await callback.answer(t("crypto.reorder.swapped", lang))
        except TelegramBadRequest:
            pass
        await _render_crypto_reorder(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return

    if action.startswith("page:"):
        try:
            page = int(action.split(":", 1)[1])
        except ValueError:
            page = 1
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname, coin_page=page,
        )
        return

    if action == "prev":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        idx = max(0, _current_wallet_idx.get(uid, 0) - 1)
        _current_coin_page[uid] = 1
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname, wallet_idx=idx, coin_page=1,
        )
        return

    if action == "next":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        idx = _current_wallet_idx.get(uid, 0) + 1
        _current_coin_page[uid] = 1
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname, wallet_idx=idx, coin_page=1,
        )
        return

    if action == "history":
        from app.bot.handlers.history import _user_history_filters, render_history
        from app.services.history_service import HistoryFilters
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            accounts = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        if accounts:
            idx = max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
            filters = HistoryFilters(account_id=accounts[idx].id)
            lock_source = True
        else:
            filters = HistoryFilters(account_type=AccountType.TON_WALLET)
            lock_source = True
        _user_history_filters[uid] = filters
        await render_history(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname, filters=filters,
            back_to="crypto:refresh",
            lock_source=lock_source,
        )
        return

    if action == "settings":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_wallet_settings_screen(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
        )
        return

    if action == "display":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        mode = _balance_display_mode.get(uid, "all")
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t('crypto.display_title', lang)}</b>\n\n{t('crypto.display_subtitle', lang)}",
            reply_markup=crypto_display_mode_keyboard(mode, lang=lang),
            parse_mode="HTML",
        )
        return

    if action.startswith("display_set:"):
        new_mode = action.split(":", 1)[1]
        if new_mode not in {"all", "min1usd"}:
            new_mode = "all"
        _balance_display_mode[uid] = new_mode
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=f"<b>{t('crypto.display_title', lang)}</b>\n\n{t('crypto.display_subtitle', lang)}",
            reply_markup=crypto_display_mode_keyboard(new_mode, lang=lang),
            parse_mode="HTML",
        )
        return

    if action == "rename":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            accounts = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
        if not accounts:
            try:
                await callback.answer(t("crypto.no_wallet", lang), show_alert=True)
            except TelegramBadRequest:
                pass
            return
        idx = max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
        acc = accounts[idx]
        _pending_crypto_rename[uid] = acc.id
        pending_state.mark(uid)
        _pending_crypto_seed_import.discard(uid)
        _pending_crypto_create_addr.pop(uid, None)
        has_custom = _is_custom_user_name(acc.display_name)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("crypto.rename_prompt", lang),
            reply_markup=crypto_rename_keyboard(lang, has_custom=has_custom),
            parse_mode="HTML",
        )
        return

    if action == "rename_clear":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            accounts = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
            if accounts:
                idx = max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
                acc = accounts[idx]
                acc.display_name = "TON wallet"
                await db.commit()
                _profile_snapshot_cache.pop(user.id, None)
        _pending_crypto_rename.pop(uid, None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return

    if action == "unlink_ask":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            accounts = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
        if not accounts:
            try:
                await callback.answer(t("crypto.no_wallet", lang), show_alert=True)
            except TelegramBadRequest:
                pass
            return
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("crypto.unlink_confirm", lang),
            reply_markup=crypto_unlink_confirm_keyboard(lang),
            parse_mode="HTML",
        )
        return

    if action == "unlink_yes":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            accounts = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
            if not accounts:
                try:
                    await callback.answer(t("crypto.no_wallet", lang), show_alert=True)
                except TelegramBadRequest:
                    pass
                return
            idx = max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
            acc = accounts[idx]
            # Если кошелёк был привязан к топику — регистрируем карантин:
            # топик нельзя использовать пока юзер не пришлёт seed обратно.
            bound_topic = acc.topic_id
            original_name = acc.display_name or "Wallet"
            previous_ref = acc.external_ref or ""
            acc.is_active = False
            acc.topic_id = None
            await db.commit()
            if bound_topic and previous_ref:
                from app.bot.handlers.topics import (
                    _invalidate_topic_class, _topic_current_icon,
                )
                prev_icon = _topic_current_icon.get((chat_id, bound_topic), "")
                await ledger.mark_topic_orphaned(
                    db, user_id=user.id, topic_id=bound_topic,
                    previous_external_ref=previous_ref,
                    original_name=original_name,
                    previous_icon_emoji_id=prev_icon,
                )
                _invalidate_topic_class(chat_id, bound_topic)
                from app.bot.handlers.topics import (
                    get_orphan_icon_id, _render_orphan_prompt,
                )
                try:
                    icon_id = await get_orphan_icon_id(bot)
                    if icon_id:
                        await bot.edit_forum_topic(
                            chat_id=chat_id, message_thread_id=bound_topic,
                            icon_custom_emoji_id=icon_id,
                        )
                except Exception:
                    pass
                try:
                    await _render_orphan_prompt(
                        bot=bot, chat_id=chat_id, thread_id=bound_topic,
                        user_id=uid, attempts_left=5,
                    )
                except Exception:
                    pass
            _profile_snapshot_cache.pop(user.id, None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        # Если отвязка произошла из топика — экран кошелька не рендерим.
        # В топике уже висит orphan-промпт + иконка ⛔️, дополнительные
        # сообщения про «пустой кошелёк» с кнопками только мешают.
        if bound_topic:
            return
        _current_wallet_idx[uid] = 0
        _current_coin_page[uid] = 1
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname, wallet_idx=0, coin_page=1,
        )
        return

    if action == "import_seed":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        _pending_crypto_seed_import.add(uid)
        pending_state.mark(uid)
        _pending_crypto_create_addr.pop(uid, None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("profile.crypto.import_prompt", lang),
            reply_markup=crypto_settings_keyboard(lang),
            parse_mode="HTML",
            disable_web_preview=True,
        )
        return

    if action == "create_wallet":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        # Тот же лимит что и new_create.
        allowed, _ = _wallet_create_check(uid)
        if not allowed:
            try:
                await callback.answer(
                    t("wallet_create_limit", lang).format(n=WALLET_CREATE_LIMIT_PER_DAY),
                    show_alert=True,
                )
            except TelegramBadRequest:
                pass
            return
        seed = _generate_seed_phrase(24)
        _pending_crypto_create_addr[uid] = seed
        pending_state.mark(uid)
        _pending_crypto_seed_import.discard(uid)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("profile.crypto.create_text", lang, seed=seed),
            reply_markup=crypto_settings_keyboard(lang),
            parse_mode="HTML",
        )
        return

    if action == "refresh":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return

    if action == "swap":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        from app.bot.handlers.swap import render_swap_main
        await render_swap_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "new_menu":
        from app.bot.panel import get_current_thread_id
        from app.bot.handlers.topics import _classify_topic
        tid_now = get_current_thread_id()
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            # Свежий (free) топик без привязанного кошелька → «Назад» не даём,
            # иначе через него можно уйти в главное меню без кошелька.
            is_free = bool(tid_now) and (
                await _classify_topic(db, user.id, chat_id, tid_now)
            ) == "free"
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        text = (
            f"<b>{t('crypto.new.title', lang)}</b>\n\n"
            + t("crypto.new.subtitle", lang)
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=crypto_new_wallet_menu_keyboard(lang, with_back=not is_free),
            parse_mode="HTML",
            disable_web_preview=True,
        )
        return

    if action == "new_import":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            existing = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
        # Back всегда возвращает на меню «создать / импорт». Раньше для юзеров
        # без кошельков мы отправляли на crypto:refresh — но в новом топике
        # (где кошелёк ещё не привязан) это открывало главный экран профиля
        # вместо ожидаемого выбора создать/импорт.
        _ = existing  # legacy
        back_target = "crypto:new_menu"
        _pending_crypto_seed_only.add(uid)
        pending_state.mark(uid)
        _pending_crypto_seed_import.discard(uid)
        _pending_crypto_addr_only.discard(uid)
        _pending_crypto_create_addr.pop(uid, None)
        _pending_crypto_rename.pop(uid, None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        text = (
            f"<b>{t('crypto.import.title', lang)}</b>\n\n"
            + t("crypto.import.subtitle", lang)
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=crypto_import_prompt_keyboard(lang, back_to=back_target),
            parse_mode="HTML",
            disable_web_preview=True,
        )
        return

    if action == "new_import_addr":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            existing = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
        _ = existing  # legacy
        back_target = "crypto:new_menu"
        _pending_crypto_addr_only.add(uid)
        pending_state.mark(uid)
        _pending_crypto_seed_only.discard(uid)
        _pending_crypto_seed_import.discard(uid)
        _pending_crypto_create_addr.pop(uid, None)
        _pending_crypto_rename.pop(uid, None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        text = (
            f"<b>{t('crypto.import_addr.title', lang)}</b>\n\n"
            + t("crypto.import_addr.subtitle", lang)
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=crypto_import_prompt_keyboard(lang, back_to=back_target),
            parse_mode="HTML",
            disable_web_preview=True,
        )
        return

    if action == "new_create":
        import logging
        log = logging.getLogger(__name__)
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            user_internal_id = user.id

        # Лимит: не больше 3 НОВЫХ кошельков в сутки. Импорт — без лимита.
        allowed, _ = _wallet_create_check(uid)
        if not allowed:
            try:
                await callback.answer(
                    t("wallet_create_limit", lang).format(n=WALLET_CREATE_LIMIT_PER_DAY),
                    show_alert=True,
                )
            except TelegramBadRequest:
                pass
            return

        # CPU-bound generation/derivation outside the DB session.
        seed = _generate_seed_phrase(24)
        address = _derive_ton_address(seed)
        if not address:
            log.error("new_create: derivation failed for fresh seed (words=%d)", len(seed.split()))
            try:
                await callback.answer(t("crypto.import.not_found", lang), show_alert=True)
            except TelegramBadRequest:
                pass
            return

        try:
            async with SessionLocal() as db:
                account = await ton_service.link_wallet(db, user_internal_id, address)
                account.encrypted_secret = _cipher.encrypt(seed)
                # Если это первый кошелёк юзера — автоматически делаем
                # его основным (is_favorite=True).
                existing = await ledger.get_active_accounts_by_type(
                    db, user_internal_id, AccountType.TON_WALLET,
                )
                if not any(getattr(w, "is_favorite", False) for w in existing):
                    account.is_favorite = True
                await db.commit()
            _profile_snapshot_cache.pop(user_internal_id, None)
            _wallet_create_record(uid)
        except Exception as exc:
            log.exception("new_create: failed to persist wallet: %s", exc)
            try:
                await callback.answer(t("crypto.import.not_found", lang), show_alert=True)
            except TelegramBadRequest:
                pass
            return

        # Switch view to the newly created wallet.
        _current_wallet_idx[uid] = 0
        _current_coin_page[uid] = 1
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        text = (
            f"<b>{t('crypto.create.success_title', lang)}</b>\n\n"
            f"{t('crypto.create.success_subtitle', lang)}\n"
            f"<code>{html.escape(seed)}</code>"
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=crypto_create_success_keyboard(lang, seed=seed),
            parse_mode="HTML",
            disable_web_preview=True,
        )
        return

    if action == "info":
        from app.bot.panel import get_current_thread_id
        thread_id = get_current_thread_id()
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            accounts = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
            # В топике кошелёк определяется привязкой topic_id, а НЕ
            # _current_wallet_idx (он глобальный на юзера). Иначе во всех
            # топиках показывается seed одного и того же кошелька.
            acc = None
            if thread_id:
                bound = await ledger.get_account_by_topic(db, user.id, thread_id)
                if bound is not None:
                    acc = next((a for a in accounts if a.id == bound.id), None)
        if not accounts:
            try:
                await callback.answer(t("crypto.no_wallet", lang), show_alert=True)
            except TelegramBadRequest:
                pass
            return
        if acc is None:
            idx = max(0, min(_current_wallet_idx.get(uid, 0), len(accounts) - 1))
            acc = accounts[idx]
        seed_clear = ""
        try:
            if acc.encrypted_secret:
                seed_clear = _cipher.decrypt(acc.encrypted_secret) or ""
        except Exception:
            seed_clear = ""
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        # Telegram HTML doesn't allow <code> inside <tg-spoiler>; use spoiler only.
        seed_block = (
            f"<tg-spoiler>{html.escape(seed_clear)}</tg-spoiler>"
            if seed_clear
            else "—"
        )
        text = (
            f"<b>{t('crypto.info.title', lang)}</b>\n\n"
            f"{t('crypto.info.seed_label', lang)}\n"
            f"{seed_block}\n\n"
            f"<blockquote>{t('crypto.info.warning', lang)}</blockquote>"
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=crypto_info_with_copy_keyboard(lang, seed=seed_clear),
            parse_mode="HTML",
            disable_web_preview=True,
        )
        return

    if action == "deposit":
        await _render_deposit_screen(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
            callback=callback, qr_shown=False,
        )
        return

    if action == "dep_show_qr":
        await _render_deposit_screen(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
            callback=callback, qr_shown=True,
        )
        return

    if action == "dep_hide_qr":
        await _render_deposit_screen(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
            callback=callback, qr_shown=False,
        )
        return

    if action == "dep_help":
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        text = (
            f"<b>{t('crypto.deposit.help_title', lang)}</b>\n\n"
            f"{t('crypto.deposit.help_body', lang)}"
        )
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=text,
            reply_markup=crypto_deposit_help_keyboard(lang),
            parse_mode="HTML",
            disable_web_preview=True,
        )
        return

    if action == "dep_check":
        # Сбрасываем кэш балансов и перерисовываем главный кошелёчный экран.
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        try:
            await callback.answer(t("crypto.deposit.check_done", lang))
        except TelegramBadRequest:
            pass
        _profile_snapshot_cache.pop(user.id, None)
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return

    # Кнопка "Связаться с поддержкой" теперь URL-кнопка → callback не приходит.

    if action == "withdraw" or action == "send_start":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        # При входе в flow сбрасываем выбор монеты и предыдущие шаги,
        # но сохраняем wallet_id (он привязан к текущему индексу).
        if action == "withdraw":
            _send_state.pop(uid, None)
        else:
            st = _send_state.get(uid, {})
            st.pop("symbol", None)
            st.pop("amount", None)
            st.pop("address", None)
            st.pop("memo", None)
            _send_state[uid] = st
        await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("send_coin_page:"):
        try:
            _send_coin_page[uid] = int(action.split(":", 1)[1])
        except ValueError:
            return
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("send_coin:"):
        sym = action.split(":", 1)[1]
        st = _send_state.get(uid) or {}
        if sym not in (st.get("coins") or {}):
            try:
                ack(callback)
            except TelegramBadRequest:
                pass
            return
        st["symbol"] = sym
        st.pop("amount", None)
        st.pop("address", None)
        st.pop("memo", None)
        _send_state[uid] = st
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "send_max":
        st = _send_state.get(uid) or {}
        sym = st.get("symbol")
        coin = (st.get("coins") or {}).get(sym) if sym else None
        if not coin:
            return
        max_amt = _send_max_amount(coin, sym)
        st["amount"] = max_amt
        # Пересчёт процентной комиссии под выбранный максимум.
        _recompute_send_fee(coin, max_amt, st.get("ton_price"))
        _send_state[uid] = st
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_addr(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "send_amount":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_amount(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "send_addr_recent":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_recents(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "send_addr_book":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_book(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "send_addr_own":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_own(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action.startswith("send_pick_recent:") or action.startswith("send_pick_book:") or action.startswith("send_pick_own:"):
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _pick_addr_from_callback(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname, action=action,
        )
        return

    if action == "book_add_pre":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        _book_pending_addr.add(uid)
        pending_state.mark(uid)
        _pending_send_addr.discard(uid)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("crypto.book.ask_addr", lang),
            reply_markup=None, parse_mode="HTML", disable_web_preview=True,
        )
        return

    if action.startswith("book_del_ask:"):
        try:
            entry_id = int(action.split(":", 1)[1])
        except ValueError:
            return
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
            entry = await ledger.get_address_book_entry(db, entry_id, user.id)
        if entry is None:
            await _render_send_book(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("crypto.book.del_confirm", lang).format(
                label=html.escape(entry.label or ""),
                addr=entry.address,
                short=_short_addr(entry.address),
            ),
            reply_markup=crypto_book_delete_confirm_keyboard(entry.id, lang),
            parse_mode="HTML", disable_web_preview=True,
        )
        return

    if action.startswith("book_del_yes:"):
        try:
            entry_id = int(action.split(":", 1)[1])
        except ValueError:
            return
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            await ledger.delete_address_book_entry(db, entry_id, user.id)
        await _render_send_book(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "book_add_after":
        # Кнопка под сообщением «✅ Отправка ... успешно завершена».
        addr = _last_send_recipient.get(uid)
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            lang = getattr(user, "language", "ru") or "ru"
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        if not addr:
            return
        _book_pending_label[uid] = (addr, "wallet")
        pending_state.mark(uid)
        short = _short_addr(addr)
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("crypto.book.ask_label", lang).format(addr=addr, short=short),
            reply_markup=None, parse_mode="HTML", disable_web_preview=True,
        )
        return

    if action == "send_change_addr":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_addr(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "send_memo":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_memo(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "send_cancel":
        _send_state.pop(uid, None)
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if action == "send_confirm":
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        await _render_send_processing(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        asyncio.create_task(_execute_send(bot=bot, uid=uid, uname=uname))
        return

    if action == "send_open_wallet":
        # Снимаем кнопку с сообщения «Отправка в процессе» и шлём кошелёк
        # как НОВОЕ сообщение, чтобы запись о процессе осталась в чате
        # и кнопку нельзя было нажать повторно.
        try:
            ack(callback)
        except TelegramBadRequest:
            pass
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname, force_new=True,
        )
        return

    try:
        ack(callback)
    except TelegramBadRequest:
        pass


@router.message(
    lambda m: bool(
        m.from_user and m.text and (
            m.from_user.id in _pending_send_amount
            or m.from_user.id in _pending_send_addr
            or m.from_user.id in _pending_send_memo
            or m.from_user.id in _book_pending_addr
            or m.from_user.id in _book_pending_label
        )
    )
)
async def profile_send_text_input(message: Message) -> None:
    if not message.from_user or not message.text or not message.bot:
        return
    uid = message.from_user.id
    # TTL-guard: pending-state застарел → не едим случайные сообщения.
    from app.bot import pending_state
    if not pending_state.fresh(uid):
        _pending_send_amount.discard(uid)
        _pending_send_addr.discard(uid)
        _pending_send_memo.discard(uid)
        _book_pending_addr.discard(uid)
        _book_pending_label.pop(uid, None)
        pending_state.clear(uid)
        return
    uname = message.from_user.username
    raw = message.text.strip()
    bot = message.bot
    chat_id = message.chat.id

    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"

    st = _send_state.get(uid) or {}
    sym = st.get("symbol")
    coin = (st.get("coins") or {}).get(sym) if sym else None

    if uid in _pending_send_amount:
        if not coin:
            _pending_send_amount.discard(uid)
            await _render_send_pick_coin(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
            return
        try:
            amount = Decimal(raw.replace(",", ".").replace(" ", ""))
        except Exception:
            return
        # Комиссия процентная — пересчитываем по фактической введённой сумме.
        # Мутируем тот же dict, что лежит в st["coins"][sym], поэтому новое
        # значение увидят все последующие экраны (адрес/подтверждение/отправка).
        _recompute_send_fee(coin, amount, st.get("ton_price"))
        # Проверка лимитов.
        fee_in_same = coin["fee_sym"] == sym
        need = amount + (coin["fee_amt"] if fee_in_same else Decimal("0"))
        if amount < coin["min_amt"] or need > coin["amount"]:
            await _render_send_amount(
                bot=bot, chat_id=chat_id, uid=uid, uname=uname,
                insufficient=True,
            )
            return
        st["amount"] = amount
        _send_state[uid] = st
        _pending_send_amount.discard(uid)
        # Удалим сообщение с цифрой — оно служебное.
        try:
            await message.delete()
        except Exception:
            pass
        await _render_send_addr(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if uid in _pending_send_addr:
        if not _is_valid_ton_address(raw):
            await message.answer(t("crypto.send.addr_invalid", lang))
            return
        wallet_id = st.get("wallet_id")
        if wallet_id:
            async with SessionLocal() as db:
                src_acc = await ledger.get_account_by_id(db, user.id, wallet_id)
            src_ref = (src_acc.external_ref if src_acc else None) or ""
            from app.services.ton_service import TonService as _TS
            if src_ref and _TS._normalize(raw) == _TS._normalize(src_ref):
                await message.answer(t("crypto.send.addr_same_wallet", lang))
                return
        st["address"] = raw
        _send_state[uid] = st
        _pending_send_addr.discard(uid)
        try:
            await message.delete()
        except Exception:
            pass
        await _render_send_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if uid in _pending_send_memo:
        if len(raw) > 50:
            await message.answer(t("crypto.send.memo_too_long", lang))
            return
        st["memo"] = raw
        _send_state[uid] = st
        _pending_send_memo.discard(uid)
        try:
            await message.delete()
        except Exception:
            pass
        await _render_send_confirm(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return

    if uid in _book_pending_addr:
        if not _is_valid_ton_address(raw):
            await message.answer(t("crypto.send.addr_invalid", lang))
            return
        _book_pending_addr.discard(uid)
        _book_pending_label[uid] = (raw, "book")
        pending_state.mark(uid)
        try:
            await message.delete()
        except Exception:
            pass
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=t("crypto.book.ask_label", lang).format(
                addr=raw, short=_short_addr(raw),
            ),
            reply_markup=None, parse_mode="HTML", disable_web_preview=True,
        )
        return

    if uid in _book_pending_label:
        addr, return_to = _book_pending_label.pop(uid)
        label = raw[:64] or _short_addr(addr)
        async with SessionLocal() as db:
            entry = await ledger.add_address_book_entry(
                db, user.id, addr, label,
            )
        try:
            await message.delete()
        except Exception:
            pass
        if entry is None:
            await message.answer(
                t("crypto.book.limit_reached", lang).format(n=8)
            )
            return
        if return_to == "book":
            await _render_send_book(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        else:
            await push_text_panel(
                bot=bot, chat_id=chat_id, user_id=uid,
                text=t("crypto.book.added", lang).format(
                    addr=addr, short=_short_addr(addr),
                ),
                reply_markup=crypto_book_back_keyboard(lang),
                parse_mode="HTML", disable_web_preview=True,
            )
        return


@router.message(
    lambda m: bool(
        m.from_user and m.text and (
            m.from_user.id in _pending_crypto_seed_only
            or m.from_user.id in _pending_crypto_addr_only
            or m.from_user.id in _pending_crypto_seed_import
            or m.from_user.id in _pending_crypto_create_addr
            or m.from_user.id in _pending_crypto_rename
        )
    )
)
async def profile_crypto_seed_input(message: Message) -> None:
    if not message.from_user or not message.text or not message.bot:
        return
    uid = message.from_user.id
    # TTL-guard: pending-state застарел (>1ч без follow-up) → не едим.
    from app.bot import pending_state
    if not pending_state.fresh(uid):
        _pending_crypto_seed_only.discard(uid)
        _pending_crypto_addr_only.discard(uid)
        _pending_crypto_seed_import.discard(uid)
        _pending_crypto_create_addr.pop(uid, None)
        _pending_crypto_rename.pop(uid, None)
        pending_state.clear(uid)
        return
    raw = message.text.strip()

    # Глобальный гард: если апдейт прилетел в УЖЕ ЗАНЯТЫЙ топик (привязан
    # кошелёк или карантин) — никакие pending seed/address ввода не
    # обрабатываем. Юзер мог случайно прислать seed сюда вместо новой
    # темы, и подменять привязку нельзя.
    from app.bot.panel import get_current_thread_id
    tid_now = get_current_thread_id()
    if tid_now:
        from app.bot.handlers.topics import _classify_topic
        async with SessionLocal() as _gdb:
            _gu = await ledger.ensure_user(_gdb, uid, message.from_user.username)
            _gst = await _classify_topic(_gdb, _gu.id, message.chat.id, tid_now)
        if _gst != "free":
            # Сбрасываем все pending-флаги связанные с seed/addr вводом —
            # на будущее это значит, что юзер должен явно перейти на нужный
            # экран в другом топике / корне.
            _pending_crypto_seed_only.discard(uid)
            _pending_crypto_seed_import.discard(uid)
            _pending_crypto_addr_only.discard(uid)
            _pending_crypto_create_addr.pop(uid, None)
            return

    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, message.from_user.username)
        lang = getattr(user, "language", "ru") or "ru"

        if uid in _pending_crypto_rename:
            account_id = _pending_crypto_rename.pop(uid)
            account = await ledger.get_account_by_id(db, user.id, account_id)
            if account and raw:
                account.display_name = raw[:255]
                await db.commit()
                _profile_snapshot_cache.pop(user.id, None)
            await render_crypto_main(
                bot=message.bot,
                chat_id=message.chat.id,
                panel_user_id=uid,
                telegram_id=uid,
                username=message.from_user.username,
            )
            return

        if uid in _pending_crypto_addr_only:
            address = raw.strip()
            if not _is_valid_ton_address(address):
                await message.answer(t("crypto.import_addr.invalid", lang))
                return
            account = await ton_service.link_wallet(db, user.id, address)
            # Никакого seed — храним только адрес (view-only).
            await db.commit()
            _pending_crypto_addr_only.discard(uid)
            _profile_snapshot_cache.pop(user.id, None)
            accounts = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET,
            )
            for i, a in enumerate(accounts):
                if a.id == account.id:
                    _current_wallet_idx[uid] = i
                    break
            _current_coin_page[uid] = 1
            await render_crypto_main(
                bot=message.bot,
                chat_id=message.chat.id,
                panel_user_id=uid,
                telegram_id=uid,
                username=message.from_user.username,
            )
            return

        if uid in _pending_crypto_seed_only:
            normalized = " ".join(w.strip().lower() for w in raw.split() if w.strip())
            # Новая чистая реализация — все либы перебираются внутри.
            from app.services.wallet_derive import derive_address_from_seed
            address, all_candidates = await derive_address_from_seed(normalized)
            import logging
            logging.getLogger(__name__).info(
                "Seed import: %d candidates, active=%s", len(all_candidates), address,
            )
            if not address:
                # Если ни один кандидат не активен — сохраняем первого по списку
                # (W5R1 от tonutils) как best-effort. Юзер может пополнить и оно
                # активируется в сети.
                if all_candidates:
                    address = all_candidates[0]
                    logging.getLogger(__name__).info(
                        "No active address found, using default candidate: %s", address,
                    )
                else:
                    err_text = (
                        f"<b>❌ {t('crypto.import.not_found', lang)}</b>\n\n"
                        + t("crypto.import.subtitle", lang)
                    )
                    await push_text_panel(
                        bot=message.bot,
                        chat_id=message.chat.id,
                        user_id=uid,
                        text=err_text,
                        reply_markup=crypto_import_prompt_keyboard(lang, back_to="crypto:new_menu"),
                        parse_mode="HTML",
                        disable_web_preview=True,
                    )
                    return
            # Запрет дубля в режиме топиков: один кошелёк — одна тема.
            from app.bot.panel import get_current_thread_id
            tid_now = get_current_thread_id()
            existing_topic = await ledger.get_topic_for_external_ref(
                db, user.id, address,
            )
            if existing_topic and tid_now and existing_topic != tid_now:
                await message.answer(t("topic.bind.duplicate", lang))
                _pending_crypto_seed_only.discard(uid)
                return
            account = await ton_service.link_wallet(db, user.id, address)
            account.encrypted_secret = _cipher.encrypt(normalized)
            await db.commit()
            _pending_crypto_seed_only.discard(uid)
            _profile_snapshot_cache.pop(user.id, None)
            # Сразу подтягиваем историю и считаем баланс, чтобы юзер сразу
            # увидел данные, а не пустой экран.
            import logging as _logging
            _slog = _logging.getLogger(__name__)
            try:
                inserted = await ton_service.sync_transactions(db, account)
                _slog.info("Seed import sync: address=%s, txs=%d", address, inserted)
            except Exception as exc:
                _slog.warning("Seed import sync failed for %s: %s", address, exc)
            try:
                live_bal = await ton_service.get_live_balance_ton(account)
                jets = await ton_service.get_jettons_detailed(account)
                _slog.info(
                    "Seed import balance: address=%s, TON=%s, jettons=%d",
                    address, live_bal, len(jets),
                )
            except Exception as exc:
                _slog.warning("Seed import balance fetch failed: %s", exc)
            # Удаляем сообщение пользователя с seed-фразой — она не должна
            # оставаться в чате в открытом виде.
            try:
                await message.delete()
            except Exception:
                pass
            # Open the just-imported wallet.
            accounts = await ledger.get_active_accounts_by_type(
                db, user.id, AccountType.TON_WALLET
            )
            for i, a in enumerate(accounts):
                if a.id == account.id:
                    _current_wallet_idx[uid] = i
                    break
            _current_coin_page[uid] = 1
            await render_crypto_main(
                bot=message.bot,
                chat_id=message.chat.id,
                panel_user_id=uid,
                telegram_id=uid,
                username=message.from_user.username,
            )
            return

        if uid in _pending_crypto_seed_import:
            parts = [p.strip() for p in raw.split("|", 1)]
            if len(parts) != 2:
                await message.answer(t("profile.crypto.import_invalid", lang))
                return
            seed_phrase, address = parts[0], parts[1]
            if not _looks_like_seed_phrase(seed_phrase) or not _is_valid_ton_address(address):
                await message.answer(t("profile.crypto.import_invalid", lang))
                return
            account = await ton_service.link_wallet(db, user.id, address)
            account.encrypted_secret = _cipher.encrypt(seed_phrase)
            await db.commit()
            _pending_crypto_seed_import.discard(uid)
            # Удаляем сообщение пользователя с seed-фразой.
            try:
                await message.delete()
            except Exception:
                pass
            await message.answer(t("profile.crypto.import_saved", lang))
        elif uid in _pending_crypto_create_addr:
            seed_phrase = _pending_crypto_create_addr[uid]
            parts = [p.strip() for p in raw.split("|", 1)]
            address = parts[1] if len(parts) == 2 and parts[0].lower() == "address" else raw
            if not _is_valid_ton_address(address):
                await message.answer(t("profile.crypto.create_invalid_addr", lang))
                return
            account = await ton_service.link_wallet(db, user.id, address)
            account.encrypted_secret = _cipher.encrypt(seed_phrase)
            await db.commit()
            _pending_crypto_create_addr.pop(uid, None)
            _wallet_create_record(uid)
            await message.answer(t("profile.crypto.create_saved", lang))

    await _render_crypto_wallet_view(
        bot=message.bot,
        chat_id=message.chat.id,
        panel_user_id=uid,
        telegram_id=uid,
        username=message.from_user.username,
    )
