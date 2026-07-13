from __future__ import annotations

import enum
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, DateTime, Enum, ForeignKey, Index, Integer, Numeric, String, Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class Currency(str, enum.Enum):
    UAH = "UAH"
    USD = "USD"
    TON = "TON"
    RUB = "RUB"
    EUR = "EUR"
    BYN = "BYN"
    PLN = "PLN"
    UZS = "UZS"
    USDT = "USDT"
    KZT = "KZT"
    GEL = "GEL"
    TRY = "TRY"
    AMD = "AMD"
    THB = "THB"
    INR = "INR"
    BRL = "BRL"
    IDR = "IDR"
    AZN = "AZN"
    AED = "AED"
    ILS = "ILS"
    KGS = "KGS"
    TJS = "TJS"
    LKR = "LKR"
    MDL = "MDL"
    # Заглушка для произвольных TON-жетонов (NOT, DOGS, HMSTR, …). Реальный
    # тикер хранится первым словом в `Transaction.description`.
    OTHER = "OTHER"


class TransactionType(str, enum.Enum):
    EXPENSE = "expense"
    INCOME = "income"


class AccountType(str, enum.Enum):
    MANUAL = "manual"
    TON_WALLET = "ton_wallet"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(255))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    base_currency: Mapped[Currency] = mapped_column(Enum(Currency, native_enum=False, create_constraint=False), default=Currency.USD)
    language: Mapped[str] = mapped_column(String(8), default="en")
    fee_payment_mode: Mapped[str] = mapped_column(String(16), default="same")
    # Реферальная система:
    # • referral_code — уникальный slug юзера для deeplink'а `?start=ref<code>`.
    # • referred_by_user_id — кто пригласил (NULL = пришёл сам).
    # • referral_pending_usd — накопленные USD-награды (ещё не выведены).
    # • referral_paid_usd — историческая сумма уже выведенных наград.
    # • referral_notify — слать ли пуш о новых зачислениях.
    referral_code: Mapped[str | None] = mapped_column(String(16), unique=True, index=True, default=None)
    referred_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True, default=None)
    referral_pending_usd: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0"))
    referral_paid_usd: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0"))
    referral_notify: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    accounts: Mapped[list[Account]] = relationship(back_populates="user")


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    account_type: Mapped[AccountType] = mapped_column(Enum(AccountType), index=True)
    # Блокчейн-сеть кошелька: "ton" (по умолчанию) | "evm". Один сид может стоять
    # за несколькими Account (TON + EVM) с разными external_ref/chain. Отправка,
    # баланс и деривация роутятся по этому полю через app/services/chains.
    chain: Mapped[str] = mapped_column(String(16), default="ton", index=True)
    display_name: Mapped[str] = mapped_column(String(255))
    external_ref: Mapped[str | None] = mapped_column(String(255), index=True)
    encrypted_secret: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(default=True)
    is_favorite: Mapped[bool] = mapped_column(default=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    # Если кошелёк привязан к топику в private-чате с ботом — храним
    # message_thread_id. NULL значит «глобальный» кошелёк, доступен из
    # корневого чата + любой топик.
    topic_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped[User] = relationship(back_populates="accounts")
    transactions: Mapped[list[Transaction]] = relationship(back_populates="account")


class Jetton(Base):
    """Жетонный справочник. Хранит master_address+ticker+decimals один раз,
    транзы ссылаются по jetton_id. Раньше тикер для `Currency.OTHER` записывался
    первым словом в `Transaction.description` (≈8-10 байт × тысячи строк)."""
    __tablename__ = "jettons"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # NULL для legacy/synthetic жетонов, у которых при бэкфилле был известен
    # только тикер из description. Новые записи через ton_service всегда
    # с master.
    master_address: Mapped[str | None] = mapped_column(String(80), unique=True, index=True)
    ticker: Mapped[str] = mapped_column(String(32), index=True)
    decimals: Mapped[int] = mapped_column(Integer, default=9)


class Address(Base):
    """Справочник TON-адресов получателей. До нормализации recipient_ref
    хранился String(128) на каждую EXPENSE-строку (≈48 байт × тысячи)."""
    __tablename__ = "addresses"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    address: Mapped[str] = mapped_column(String(80), unique=True, index=True)


class Category(Base):
    """Справочник категорий. Раньше category String(128) на каждой транзе."""
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)


class Transaction(Base):
    __tablename__ = "transactions"
    # The hot query path (history view, profile chart) filters by user_id AND a
    # created_at range. A composite index serves that in one shot instead of
    # intersecting two single-column indexes.
    __table_args__ = (
        Index("ix_transactions_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    tx_type: Mapped[TransactionType] = mapped_column(Enum(TransactionType), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    currency: Mapped[Currency] = mapped_column(Enum(Currency, native_enum=False, create_constraint=False), index=True)
    # Новые FK на справочники (фаза 1 нормализации). Старые колонки
    # category/recipient_ref/description оставлены NULLABLE для совместимости
    # на время миграции — выпиливаются при переезде на Postgres (фаза 4).
    jetton_id: Mapped[int | None] = mapped_column(ForeignKey("jettons.id"), nullable=True, index=True)
    recipient_address_id: Mapped[int | None] = mapped_column(ForeignKey("addresses.id"), nullable=True, index=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), nullable=True, index=True)
    category: Mapped[str] = mapped_column(String(128), default="other")
    description: Mapped[str] = mapped_column(String(512), default="")
    external_tx_id: Mapped[str | None] = mapped_column(String(255), index=True)
    # Для EXPENSE — куда уходило (canonical UQ/EQ). Используется в «недавних».
    recipient_ref: Mapped[str | None] = mapped_column(String(128), index=True)
    notified: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    account: Mapped[Account] = relationship(back_populates="transactions")


class AddressBook(Base):
    """Сохранённые TON-адреса юзера (макс 8 на юзера, enforce в ledger)."""
    __tablename__ = "address_book"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    address: Mapped[str] = mapped_column(String(128))
    label: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class OrphanedTopic(Base):
    """
    Топик, у которого юзер отвязал кошелёк. До тех пор пока юзер не пришлёт
    seed-фразу ТОГО кошелька (либо не удалит топик руками / не исчерпает
    попытки), бот блокирует любую активность в топике сообщением «подключи
    обратно или удали». Мы помним previous_external_ref чтобы валидировать
    seed, и original_name чтобы вернуть имя без префикса при успехе.
    """
    __tablename__ = "orphaned_topics"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    topic_id: Mapped[int] = mapped_column(BigInteger, index=True)
    previous_external_ref: Mapped[str] = mapped_column(String(255))
    original_name: Mapped[str] = mapped_column(String(255), default="")
    # Сохраняем custom_emoji_id иконки топика, которая стояла до отвязки —
    # чтобы при успешном реконнекте вернуть её, а не дефолтную «первую букву».
    previous_icon_emoji_id: Mapped[str] = mapped_column(String(64), default="")
    attempts_left: Mapped[int] = mapped_column(Integer, default=5)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class BalanceSnapshot(Base):
    __tablename__ = "balance_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    balance: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    currency: Mapped[Currency] = mapped_column(Enum(Currency, native_enum=False, create_constraint=False))
    snapshot_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class FxRate(Base):
    __tablename__ = "fx_rates"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    base_currency: Mapped[Currency] = mapped_column(Enum(Currency, native_enum=False, create_constraint=False))
    quote_currency: Mapped[Currency] = mapped_column(Enum(Currency, native_enum=False, create_constraint=False))
    rate: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    rate_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class DailyRateSnapshot(Base):
    """Daily USD-rate snapshot per currency, used for period-over-period % deltas."""
    __tablename__ = "daily_rate_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    ccy_code: Mapped[str] = mapped_column(String(8), index=True)
    usd_rate: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    snapshot_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class ProfileSnapshot(Base):
    """Daily aggregate snapshot used to compute period-over-period deltas in profile."""
    __tablename__ = "profile_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    snapshot_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    total_usd: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0"))
    total_uah: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0"))
    mono_usd: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0"))
    ton_usd: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0"))
    # gifts_usd — legacy-колонка (фича подарков удалена); оставлена ради
    # совместимости со старыми снапшотами, всегда пишется 0.
    gifts_usd: Mapped[Decimal] = mapped_column(Numeric(14, 4), default=Decimal("0"))


class NotificationSetting(Base):
    """Пер-юзерная настройка уведомлений по ключу-категории.

    state: 'off' (выкл) | 'silent' (вкл без звука) | 'on' (вкл со звуком).
    Отсутствие строки = дефолт 'on'. Ключи кошельков — 'wallet_<account_id>'."""
    __tablename__ = "notification_settings"
    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_notif_user_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    key: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(String(16), default="on")


class GeneratedReport(Base):
    __tablename__ = "generated_reports"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    period: Mapped[str] = mapped_column(String(16), index=True)
    file_path: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ChequeStatus(str, enum.Enum):
    ACTIVE = "active"
    DEPLETED = "depleted"   # все активации использованы
    CANCELLED = "cancelled"  # автор удалил, средства возвращены


class Cheque(Base):
    """
    Криптовалютный чек — создатель присылает деньги в treasury wallet,
    активаторы получают порциями. Один Cheque = одна или несколько
    активаций (количество в total_activations).
    """
    __tablename__ = "cheques"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # Публичный slug для ссылок (t.me/bot?start=cheque_<slug>).
    slug: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    creator_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # Валюта чека ("TON", "USDT", "USDC", и т.д. — что было выбрано при создании).
    currency: Mapped[str] = mapped_column(String(16))
    # Для жетонов: master-адрес и decimals, чтобы treasury знал куда слать.
    jetton_master: Mapped[str | None] = mapped_column(String(255), default=None)
    jetton_decimals: Mapped[int] = mapped_column(Integer, default=9)
    # Сумма ОДНОЙ активации (в единицах валюты чека).
    amount_per_activation: Mapped[Decimal] = mapped_column(Numeric(28, 9))
    total_activations: Mapped[int] = mapped_column(Integer, default=1)
    remaining_activations: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[ChequeStatus] = mapped_column(
        Enum(ChequeStatus), default=ChequeStatus.ACTIVE, index=True,
    )
    # Опциональные параметры (этапы 2-4): описание, медиа, ограничения.
    description: Mapped[str | None] = mapped_column(Text, default=None)
    media_file_id: Mapped[str | None] = mapped_column(String(255), default=None)
    # 'photo' | 'animation' | 'video' | 'document'. Нужен чтобы при
    # отрисовке выбрать правильный send_/edit_ метод (фото → send_photo,
    # GIF → send_animation и т.д.).
    media_type: Mapped[str | None] = mapped_column(String(16), default=None)
    password_hash: Mapped[str | None] = mapped_column(String(128), default=None)
    pinned_username: Mapped[str | None] = mapped_column(String(64), default=None)
    require_premium: Mapped[bool] = mapped_column(default=False)
    require_referral: Mapped[bool] = mapped_column(default=False)
    rating_threshold: Mapped[int] = mapped_column(Integer, default=0)
    # JSON-список (channel_id, channel_name, username?, invite_link?) для проверки подписки.
    sub_channels_json: Mapped[str | None] = mapped_column(Text, default=None)
    # Слать ли активатору ссылку на канал, если он не подписан.
    sub_send_link: Mapped[bool] = mapped_column(default=True)
    # JSON-список (channel_id, channel_name, username?, boost_link?) для проверки бустов.
    boost_channels_json: Mapped[str | None] = mapped_column(Text, default=None)
    # Хеш транзы создания → treasury (для аудита).
    fund_tx_hash: Mapped[str | None] = mapped_column(String(128), default=None)
    # Топик откуда был создан чек (если был) — туда же шлются нотификации
    # об активациях. Если None — отправляем в корневой чат автора.
    creator_topic_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    # Inline-сообщение откуда чек был расшарен (через @bot inline mode).
    # Используется чтобы после активации/исчерпания editить кнопку
    # «Получить …» → «✅ Получено: …».
    inline_message_id: Mapped[str | None] = mapped_column(String(128), default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True,
    )


class ReferralReward(Base):
    """
    Зачисление реферальной награды. Создаётся при каждом event'е который
    генерит фи (отправка → 30%, P2P → 20% когда реализуется).
    """
    __tablename__ = "referral_rewards"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    referrer_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    referee_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    source: Mapped[str] = mapped_column(String(32))  # 'send_fee' | 'p2p_fee'
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(14, 6))
    fee_currency: Mapped[str] = mapped_column(String(16))
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(28, 9))
    paid_out: Mapped[bool] = mapped_column(default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class ChequeActivation(Base):
    """Одна активация конкретного чека одним юзером."""
    __tablename__ = "cheque_activations"
    # One activation per (cheque, user). Belt-and-suspenders against the
    # double-activation race: even if two reservations slip past the in-app
    # lock, the second INSERT fails here. Declared on the model so fresh DBs
    # get it; not retro-applied to prod (existing rows may pre-date it).
    __table_args__ = (
        UniqueConstraint(
            "cheque_id", "activator_user_id",
            name="uq_cheque_activation_per_user",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    cheque_id: Mapped[int] = mapped_column(
        ForeignKey("cheques.id"), index=True,
    )
    activator_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), index=True,
    )
    # Адрес куда было отправлено (основной кошелёк активатора на момент клика).
    recipient_address: Mapped[str] = mapped_column(String(255))
    payout_tx_hash: Mapped[str | None] = mapped_column(String(128), default=None)
    activated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True,
    )


class InvoiceStatus(str, enum.Enum):
    ACTIVE = "active"
    CLOSED = "closed"   # достигнута сумма закрытия / автор закрыл (архив)


class Invoice(Base):
    """
    Счёт на оплату — создатель публикует, другие пользователи платят ему
    напрямую (плательщик → primary-кошелёк создателя). В отличие от чека,
    деньги идут НЕ через treasury, а прямым переводом.
    """
    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    creator_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # 'single' (одноразовый) | 'multi' (многоразовый).
    kind: Mapped[str] = mapped_column(String(8), default="multi")
    # JSON-список принимаемых валют [{symbol, master?, decimals?}].
    accepted_currencies_json: Mapped[str | None] = mapped_column(Text, default=None)
    # Принимать любые валюты (тогда accepted_currencies_json игнорируется).
    accept_any: Mapped[bool] = mapped_column(default=False)
    # Сумма закрытия в USD (None — без ограничения).
    close_amount_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), default=None)
    # Мин. сумма одной оплаты в USD (None — без ограничения).
    min_payment_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), default=None)
    # Фикс-сумма к оплате в валюте счёта (инлайн-счета). None — произвольная.
    fixed_amount: Mapped[Decimal | None] = mapped_column(Numeric(28, 9), default=None)
    # Сколько собрано в USD-эквиваленте и сколько платежей.
    collected_usd: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=0)
    payments_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[InvoiceStatus] = mapped_column(
        Enum(InvoiceStatus, native_enum=False, create_constraint=False),
        default=InvoiceStatus.ACTIVE, index=True,
    )
    description: Mapped[str | None] = mapped_column(Text, default=None)
    media_file_id: Mapped[str | None] = mapped_column(String(255), default=None)
    media_type: Mapped[str | None] = mapped_column(String(16), default=None)
    # Разрешена ли анонимная оплата / комментарии плательщика.
    anonymous_allowed: Mapped[bool] = mapped_column(default=True)
    comments_allowed: Mapped[bool] = mapped_column(default=True)
    # Сообщение-награда, которое плательщик увидит после оплаты.
    reward_message: Mapped[str | None] = mapped_column(Text, default=None)
    creator_topic_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    inline_message_id: Mapped[str | None] = mapped_column(String(128), default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True,
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class InvoicePayment(Base):
    """Одна оплата счёта одним плательщиком."""
    __tablename__ = "invoice_payments"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"), index=True)
    payer_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(28, 9))
    currency: Mapped[str] = mapped_column(String(16))
    usd_value: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=0)
    comment: Mapped[str | None] = mapped_column(Text, default=None)
    anonymous: Mapped[bool] = mapped_column(default=False)
    tx_hash: Mapped[str | None] = mapped_column(String(128), default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True,
    )


# ---------------------------------------------------------------------------
# Подписки (subscriptions) — автор подключает канал/группу, создаёт тарифы,
# пользователи оформляют платные подписки. См. фазы в памяти.
# ---------------------------------------------------------------------------


class SubChannel(Base):
    """Подключённый автором канал/группа для платных подписок."""
    __tablename__ = "sub_channels"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)  # telegram chat id (-100…)
    chat_type: Mapped[str] = mapped_column(String(16))           # channel|group|supergroup
    title: Mapped[str] = mapped_column(String(255))
    username: Mapped[str | None] = mapped_column(String(255), default=None)
    invite_link: Mapped[str | None] = mapped_column(String(512), default=None)
    # Привязанная группа (участников удаляют при истечении подписки) — фаза 6.
    linked_group_chat_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    is_active: Mapped[bool] = mapped_column(default=True)        # подключён
    creator_topic_id: Mapped[int | None] = mapped_column(BigInteger, default=None)
    connected_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True,
    )


class SubTariff(Base):
    """Тариф канала: частота списания, цена, валюты оплаты, реф-привлечение."""
    __tablename__ = "sub_tariffs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("sub_channels.id"), index=True)
    # Кастомное название; если None — авто (Первый/Второй/…).
    name: Mapped[str | None] = mapped_column(String(64), default=None)
    period_days: Mapped[int] = mapped_column(Integer, default=30)   # частота списания
    price_usd: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=0)
    accepted_currencies_json: Mapped[str | None] = mapped_column(Text, default=None)
    accept_any: Mapped[bool] = mapped_column(default=False)
    referral_pct: Mapped[int] = mapped_column(Integer, default=0)   # 0..50
    # active (виден новым) | hidden (скрыт, продление разрешено) | blocked (никому).
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Subscription(Base):
    """Подписка одного пользователя на канал по конкретному тарифу."""
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    subscriber_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("sub_channels.id"), index=True)
    tariff_id: Mapped[int] = mapped_column(ForeignKey("sub_tariffs.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)  # active|cancelled|expired
    auto_renew: Mapped[bool] = mapped_column(default=True)
    price_usd: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=0)
    currency: Mapped[str | None] = mapped_column(String(16), default=None)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(28, 9), default=None)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, default=None, index=True)
    next_payment_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # Стадия отправленных напоминаний об истечении: 0=нет, 1=за сутки, 2=за 12ч.
    reminder_stage: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SubSpecialOffer(Base):
    """Спецпредложение (скидка) для тарифа. Одно активное на тариф."""
    __tablename__ = "sub_special_offers"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tariff_id: Mapped[int] = mapped_column(ForeignKey("sub_tariffs.id"), index=True)
    discount_pct: Mapped[int] = mapped_column(Integer, default=10)     # 5..90
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    max_subscribers: Mapped[int | None] = mapped_column(Integer, default=None)  # None = неограничено
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    new_only: Mapped[bool] = mapped_column(default=False)   # только новым подписчикам
    old_only: Mapped[bool] = mapped_column(default=False)   # только старым подписчикам
    is_active: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# P2P Маркет
# ---------------------------------------------------------------------------

class P2PProfile(Base):
    """P2P-профиль юзера: публичный ник + валюта отображения объявлений.

    Отдельная таблица (а не колонки в users), чтобы не тащить миграцию users
    на Postgres — новые таблицы создаются `create_all` на обоих бэкендах.
    `first_trade_at` кэшируется при первой сделке (для «Первая сделка: …»)."""
    __tablename__ = "p2p_profiles"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    nickname: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    display_currency: Mapped[str] = mapped_column(String(8), default="USD")
    # Тихие часы: объявления юзера скрыты из маркета внутри [quiet_from, quiet_to).
    # Хранятся как минуты от полуночи в ЛОКАЛЬНОМ часовом поясе юзера (users.timezone).
    # None/None = выключено. Окно может переходить через полночь (from > to).
    quiet_from: Mapped[int | None] = mapped_column(Integer, default=None)
    quiet_to: Mapped[int | None] = mapped_column(Integer, default=None)
    first_trade_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class P2PPaymentMethod(Base):
    """Платёжные реквизиты юзера для P2P. `method_key` — слаг способа из
    каталога (см. p2p_service.PAYMENT_METHODS), `details` — сами реквизиты."""
    __tablename__ = "p2p_payment_methods"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    currency: Mapped[str] = mapped_column(String(8))         # RUB/UAH/USD/…
    method_key: Mapped[str] = mapped_column(String(32))      # sbp/sber/tbank/…
    details: Mapped[str] = mapped_column(String(256))        # номер карты/телефона/…
    name: Mapped[str | None] = mapped_column(String(32), default=None)  # пользоват. название
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class P2PAd(Base):
    """Объявление P2P (покупка/продажа крипты за фиат)."""
    __tablename__ = "p2p_ads"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(String(16), unique=True, index=True)  # PA99269
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    ad_type: Mapped[str] = mapped_column(String(8), index=True)   # buy|sell
    crypto: Mapped[str] = mapped_column(String(16))              # USDT/TON/NOT/…
    fiat_currency: Mapped[str] = mapped_column(String(8))        # USD/RUB/UAH/…
    rate_type: Mapped[str] = mapped_column(String(8), default="fixed")  # fixed|float
    rate_value: Mapped[Decimal] = mapped_column(Numeric(20, 8), default=0)   # цена за 1 крипту в фиате
    rate_pct: Mapped[int | None] = mapped_column(Integer, default=None)      # % от биржевого (float)
    amount_crypto: Mapped[Decimal] = mapped_column(Numeric(28, 9), default=0)  # объём объявления
    min_limit: Mapped[Decimal] = mapped_column(Numeric(20, 4), default=0)     # мин. сделка в фиате
    max_limit: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), default=None)  # макс (None=без огранич.)
    payment_time_min: Mapped[int] = mapped_column(Integer, default=15)        # минут на оплату
    payment_method_ids: Mapped[str | None] = mapped_column(Text, default=None)  # JSON [id,…]
    description: Mapped[str | None] = mapped_column(String(512), default=None)
    # active (виден в списке) | hidden (только по ссылке) | inactive (черновик) | closed
    status: Mapped[str] = mapped_column(String(16), default="inactive", index=True)
    # Ограничения доступа: мин. сделок / объём USD / % позитива (None=любое).
    req_trades: Mapped[int | None] = mapped_column(Integer, default=None)
    req_volume: Mapped[int | None] = mapped_column(Integer, default=None)
    req_rating: Mapped[int | None] = mapped_column(Integer, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class P2PTrade(Base):
    """Сделка P2P между инициатором и владельцем объявления."""
    __tablename__ = "p2p_trades"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(String(16), unique=True, index=True)  # D38240522
    ad_id: Mapped[int] = mapped_column(ForeignKey("p2p_ads.id"), index=True)
    initiator_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    counterpart_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    trade_type: Mapped[str] = mapped_column(String(8))          # buy|sell (со стороны инициатора)
    crypto: Mapped[str] = mapped_column(String(16))
    fiat_currency: Mapped[str] = mapped_column(String(8))
    amount_crypto: Mapped[Decimal] = mapped_column(Numeric(28, 9), default=0)
    amount_fiat: Mapped[Decimal] = mapped_column(Numeric(20, 4), default=0)
    rate: Mapped[Decimal] = mapped_column(Numeric(20, 8), default=0)
    payment_method_id: Mapped[int | None] = mapped_column(Integer, default=None)
    # Кошелёк, выбранный инициатором: источник (для sell) или приёмник (для buy).
    initiator_account_id: Mapped[int | None] = mapped_column(Integer, default=None)
    # Топики (message_thread_id), где каждая сторона вела сделку — туда шлём
    # уведомления по сделке (отзыв-уведомление идёт в общий чат, не сюда).
    initiator_thread_id: Mapped[int | None] = mapped_column(Integer, default=None)
    counterpart_thread_id: Mapped[int | None] = mapped_column(Integer, default=None)
    # pending | active | paid | completed | cancelled
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    proof_file_id: Mapped[str | None] = mapped_column(String(256), default=None)
    proof_file_type: Mapped[str | None] = mapped_column(String(16), default=None)  # photo|document
    # Инициатор сделки потребовал обязательное подтверждение оплаты: покупатель
    # не может отметить «оплачено», пока не прикрепит скриншот/файл.
    require_proof: Mapped[bool] = mapped_column(default=False)
    # Тайминги для средних сроков (оплата покупателем / перевод монет).
    pay_seconds: Mapped[int | None] = mapped_column(Integer, default=None)
    release_seconds: Mapped[int | None] = mapped_column(Integer, default=None)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    timeout_notified: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # Смарт-контракт-эскроу (когда сделка идёт через контракт, а не старый
    # кастодиальный кошелёк). escrow_address заполнен → сделка на контракте:
    # это же служит флагом сосуществования со старой схемой при доведении
    # незавершённых сделок. lock_tx/release_tx — хеши on-chain операций.
    escrow_address: Mapped[str | None] = mapped_column(String(80), default=None)
    lock_tx: Mapped[str | None] = mapped_column(String(80), default=None)
    release_tx: Mapped[str | None] = mapped_column(String(80), default=None)


class P2PReview(Base):
    """Отзыв по завершённой сделке (один на сторону)."""
    __tablename__ = "p2p_reviews"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    trade_id: Mapped[int] = mapped_column(ForeignKey("p2p_trades.id"), index=True)
    reviewer_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    reviewee_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    rating: Mapped[str] = mapped_column(String(8))    # pos|neg
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(20, 4), default=0)
    comment: Mapped[str | None] = mapped_column(String(512), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class P2PBlacklist(Base):
    """Пользователь заблокировал другого в P2P."""
    __tablename__ = "p2p_blacklist"
    __table_args__ = (UniqueConstraint("user_id", "blocked_user_id", name="uq_p2p_block"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    blocked_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class P2PFavorite(Base):
    """Пользователь добавил другого в избранное в P2P."""
    __tablename__ = "p2p_favorites"
    __table_args__ = (UniqueConstraint("user_id", "favorite_user_id", name="uq_p2p_fav"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    favorite_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class TopicMigration(Base):
    """Маркер «топики юзера уже пересозданы в этом боте».

    При переезде на новый бот (новый токен, та же БД) старые `Account.topic_id`
    указывают на топики чата со СТАРЫМ ботом, которых в новом чате нет. На
    первом `/start` в новом боте мы пересоздаём форум-топики и перепривязываем
    кошельки (см. profile._recover_user_topics). Эта таблица — идемпотентность:
    одна строка на юзера = «восстановление выполнено, больше не повторять»."""
    __tablename__ = "topic_migrations"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    migrated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class FeeLedger(Base):
    """Учёт дохода/расхода для аналитики (выгрузка в Google Sheets).

    Пишется по факту каждой операции: kind='income' (комиссии send/swap/
    invoice/subscription/p2p) или 'expense' (реф-выплаты, газ-спонсор). Сумма
    всегда в USD. Данные копятся только вперёд — за прошлые месяцы строк нет.
    Запись делается в отдельной транзакции и не должна влиять на саму операцию."""
    __tablename__ = "fee_ledger"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(8), index=True)        # income | expense
    category: Mapped[str] = mapped_column(String(32), index=True)   # send|swap|invoice|subscription|p2p|referral|gas
    usd: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0"))
    note: Mapped[str | None] = mapped_column(String(128), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class TaskCompletion(Base):
    """Факт успешного выполнения задания («Задания» в главном меню).

    Задания определяются вручную в коде (`app/services/task_service.py`).
    Одна строка = одна выданная награда конкретному юзеру за конкретное
    задание. UNIQUE(task_slug, user_id) не даёт получить награду дважды;
    COUNT по task_slug = глобальный лимит выполнений."""
    __tablename__ = "task_completions"
    __table_args__ = (
        UniqueConstraint("task_slug", "user_id", name="uq_task_user"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    task_slug: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    reward_amount: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0"))
    reward_symbol: Mapped[str] = mapped_column(String(16), default="USDT")
    tx_hash: Mapped[str | None] = mapped_column(String(128), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
