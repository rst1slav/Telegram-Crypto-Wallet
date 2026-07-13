from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Account,
    AccountType,
    AddressBook,
    Currency,
    Transaction,
    TransactionType,
    User,
)


ADDRESS_BOOK_MAX = 8
from app.services.manual_input_parser import parse_manual_input


_SUPPORTED_LANGS = {"ru", "en", "uk"}


def _detect_default_lang(language_code: str | None) -> str:
    """
    Telegram language_code → наш поддерживаемый язык. ru/en/uk напрямую,
    всё остальное (включая None) → 'en'. Для be/kk берём ru (близкие
    русскоязычные регионы) — компромисс, можно потом поменять.
    """
    code = (language_code or "").lower().strip()
    if not code:
        return "en"
    primary = code.split("-")[0]  # "ru-RU" → "ru"
    if primary in _SUPPORTED_LANGS:
        return primary
    if primary in {"be", "kk", "ky", "tg", "uz"}:
        return "ru"
    return "en"


class LedgerService:
    async def ensure_user(
        self,
        db: AsyncSession,
        telegram_id: int,
        username: str | None,
        *,
        language_code: str | None = None,
    ) -> User:
        user = (
            await db.execute(select(User).where(User.telegram_id == telegram_id))
        ).scalars().first()
        if user:
            return user

        # Дефолты для нового юзера: язык подтягиваем из TG, остальное —
        # «нейтральные» значения (USD/UTC), юзер дальше сам выберет
        # удобные в настройках.
        lang = _detect_default_lang(language_code)
        user = User(
            telegram_id=telegram_id,
            username=username,
            base_currency=Currency.USD,
            timezone="UTC",
            language=lang,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user

    async def ensure_manual_account(self, db: AsyncSession, user_id: int) -> Account:
        account = (
            await db.execute(
                select(Account).where(and_(Account.user_id == user_id, Account.account_type == AccountType.MANUAL))
            )
        ).scalars().first()
        if account:
            return account

        account = Account(user_id=user_id, account_type=AccountType.MANUAL, display_name="Manual account")
        db.add(account)
        await db.commit()
        await db.refresh(account)
        return account

    async def add_manual_transaction(self, db: AsyncSession, user_id: int, text: str) -> Transaction:
        from app.services.normalization import get_or_create_category
        parsed = parse_manual_input(text)
        account = await self.ensure_manual_account(db, user_id)
        cat_obj = await get_or_create_category(db, parsed.category)
        tx = Transaction(
            user_id=user_id,
            account_id=account.id,
            tx_type=parsed.tx_type,
            amount=parsed.amount,
            currency=parsed.currency,
            category=parsed.category,
            category_id=cat_obj.id if cat_obj else None,
            description=parsed.description,
            created_at=datetime.utcnow(),
        )
        db.add(tx)
        await db.commit()
        await db.refresh(tx)
        return tx

    async def balance_by_currency(
        self,
        db: AsyncSession,
        user_id: int,
        account_types: list[AccountType] | None = None,
    ) -> dict[Currency, Decimal]:
        return await self.balance_by_currency_for_account_types(
            db,
            user_id,
            account_types or [AccountType.MANUAL, AccountType.TON_WALLET],
        )

    async def balance_by_currency_for_account_types(
        self,
        db: AsyncSession,
        user_id: int,
        account_types: list[AccountType],
    ) -> dict[Currency, Decimal]:
        expense_case = func.sum(case((Transaction.tx_type == TransactionType.EXPENSE, Transaction.amount), else_=0))
        income_case = func.sum(case((Transaction.tx_type == TransactionType.INCOME, Transaction.amount), else_=0))
        stmt = (
            select(Transaction.currency, income_case.label("income"), expense_case.label("expense"))
            .join(Account, Account.id == Transaction.account_id)
            .where(
                Transaction.user_id == user_id,
                Account.account_type.in_(account_types),
            )
            .group_by(Transaction.currency)
        )
        rows = (await db.execute(stmt)).all()
        result: dict[Currency, Decimal] = {}
        for currency, income, expense in rows:
            result[currency] = Decimal(income or 0) - Decimal(expense or 0)
        return result

    async def get_active_accounts_by_type(
        self,
        db: AsyncSession,
        user_id: int,
        account_type: AccountType,
    ) -> list[Account]:
        rows = await db.execute(
            select(Account).where(
                and_(
                    Account.user_id == user_id,
                    Account.account_type == account_type,
                    Account.is_active.is_(True),
                )
            ).order_by(Account.sort_order, Account.id)
        )
        return list(rows.scalars().all())

    async def get_account_by_id(
        self,
        db: AsyncSession,
        user_id: int,
        account_id: int,
    ) -> Account | None:
        return (
            await db.execute(
                select(Account).where(
                    and_(Account.id == account_id, Account.user_id == user_id)
                )
            )
        ).scalars().first()

    async def get_topic_for_external_ref(
        self,
        db: AsyncSession,
        user_id: int,
        external_ref: str,
    ) -> int | None:
        """
        Если этот же external_ref уже привязан к какому-то топику —
        возвращаем его topic_id, иначе None. Нужно для запрета повторно
        биндить один кошелёк к двум разным темам.
        """
        row = (
            await db.execute(
                select(Account.topic_id).where(
                    and_(
                        Account.user_id == user_id,
                        Account.account_type == AccountType.TON_WALLET,
                        Account.external_ref == external_ref,
                        Account.topic_id.is_not(None),
                    )
                ).limit(1)
            )
        ).first()
        return row[0] if row else None

    async def get_account_by_topic(
        self,
        db: AsyncSession,
        user_id: int,
        topic_id: int,
    ) -> Account | None:
        """Кошелёк, привязанный к конкретному топику. Детерминированный
        порядок (по id) — на случай если из-за прошлых багов в один топик
        попало несколько аккаунтов, всегда выбираем самый «ранний»."""
        return (
            await db.execute(
                select(Account).where(
                    and_(
                        Account.user_id == user_id,
                        Account.topic_id == topic_id,
                        Account.is_active.is_(True),
                    )
                ).order_by(Account.id).limit(1)
            )
        ).scalars().first()

    async def bind_account_to_topic(
        self,
        db: AsyncSession,
        account_id: int,
        topic_id: int | None,
    ) -> None:
        """Привязывает кошелёк к топику (или отвязывает если topic_id=None)."""
        acc = (
            await db.execute(select(Account).where(Account.id == account_id))
        ).scalars().first()
        if acc:
            acc.topic_id = topic_id
            await db.commit()

    async def get_unbound_active_accounts(
        self,
        db: AsyncSession,
        user_id: int,
        account_type: AccountType,
    ) -> list[Account]:
        """Кошельки нужного типа, ещё не привязанные ни к какому топику."""
        rows = await db.execute(
            select(Account).where(
                and_(
                    Account.user_id == user_id,
                    Account.account_type == account_type,
                    Account.is_active.is_(True),
                    Account.topic_id.is_(None),
                )
            ).order_by(Account.sort_order, Account.id)
        )
        return list(rows.scalars().all())

    async def mark_topic_orphaned(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        topic_id: int,
        previous_external_ref: str,
        original_name: str,
        previous_icon_emoji_id: str = "",
        attempts: int = 5,
    ) -> None:
        """
        Регистрирует «карантинную» запись по топику. Идемпотентно.
        previous_icon_emoji_id — сохраняем чтоб при реконнекте вернуть
        ровно ту иконку, которая стояла до отвязки.
        """
        from app.db.models import OrphanedTopic
        existing = (
            await db.execute(
                select(OrphanedTopic).where(
                    OrphanedTopic.user_id == user_id,
                    OrphanedTopic.topic_id == topic_id,
                )
            )
        ).scalars().first()
        if existing:
            existing.previous_external_ref = previous_external_ref
            existing.original_name = original_name
            existing.previous_icon_emoji_id = previous_icon_emoji_id
            existing.attempts_left = attempts
        else:
            db.add(OrphanedTopic(
                user_id=user_id,
                topic_id=topic_id,
                previous_external_ref=previous_external_ref,
                original_name=original_name,
                previous_icon_emoji_id=previous_icon_emoji_id,
                attempts_left=attempts,
            ))
        await db.commit()
        # Сбрасываем негатив-кеш orphan-проверок в middleware, чтобы клики по
        # только что отвязанному топику начали глушиться сразу, а не через TTL.
        try:
            from app.bot.handlers.topics import _invalidate_orphan_neg_cache
            _invalidate_orphan_neg_cache()
        except Exception:
            pass

    async def list_recent_recipients(
        self, db: AsyncSession, user_id: int, limit: int = 5,
    ) -> list[str]:
        """Последние уникальные TON-адреса, на которые юзер отправлял.

        Авторский FEE_WALLET (куда уходит сервисная комиссия каждого
        перевода) не светим — это служебный поток, в «недавних» он юзеру
        не нужен.
        """
        from app.services.send_service import FEE_WALLET_ADDRESS
        from app.db.models import Address, Category
        # Используем нормализованную схему: JOIN на addresses через
        # recipient_address_id. Для legacy-строк (recipient_address_id IS NULL,
        # но recipient_ref не пуст) — fallback через COALESCE-подзапрос.
        rows = (
            await db.execute(
                select(
                    func.coalesce(Address.address, Transaction.recipient_ref).label("addr"),
                    func.max(Transaction.created_at).label("last_at"),
                )
                .join(Account, Account.id == Transaction.account_id)
                .outerjoin(Address, Address.id == Transaction.recipient_address_id)
                .outerjoin(Category, Category.id == Transaction.category_id)
                .where(
                    Transaction.user_id == user_id,
                    Transaction.tx_type == TransactionType.EXPENSE,
                    Account.account_type == AccountType.TON_WALLET,
                    func.coalesce(Address.address, Transaction.recipient_ref).is_not(None),
                    func.coalesce(Address.address, Transaction.recipient_ref) != "",
                    func.coalesce(Address.address, Transaction.recipient_ref) != FEE_WALLET_ADDRESS,
                    func.coalesce(Category.name, Transaction.category) != "crypto_fee_merged",
                )
                .group_by(func.coalesce(Address.address, Transaction.recipient_ref))
                .order_by(func.max(Transaction.created_at).desc())
                .limit(limit)
            )
        ).all()
        return [r[0] for r in rows]

    async def list_address_book(
        self, db: AsyncSession, user_id: int,
    ) -> list[AddressBook]:
        return list((
            await db.execute(
                select(AddressBook)
                .where(AddressBook.user_id == user_id)
                .order_by(AddressBook.created_at.asc())
                .limit(ADDRESS_BOOK_MAX)
            )
        ).scalars().all())

    async def get_address_book_entry(
        self, db: AsyncSession, entry_id: int, user_id: int,
    ) -> AddressBook | None:
        return (
            await db.execute(
                select(AddressBook).where(
                    and_(AddressBook.id == entry_id, AddressBook.user_id == user_id)
                )
            )
        ).scalars().first()

    async def add_address_book_entry(
        self, db: AsyncSession, user_id: int, address: str, label: str,
    ) -> AddressBook | None:
        """Возвращает entry или None если лимит достигнут / адрес уже есть."""
        existing = (
            await db.execute(
                select(AddressBook).where(
                    and_(
                        AddressBook.user_id == user_id,
                        AddressBook.address == address,
                    )
                )
            )
        ).scalars().first()
        if existing:
            return existing
        count = (
            await db.execute(
                select(func.count(AddressBook.id)).where(AddressBook.user_id == user_id)
            )
        ).scalar_one()
        if (count or 0) >= ADDRESS_BOOK_MAX:
            return None
        entry = AddressBook(
            user_id=user_id, address=address, label=(label or "")[:64],
        )
        db.add(entry)
        await db.commit()
        await db.refresh(entry)
        return entry

    async def delete_address_book_entry(
        self, db: AsyncSession, entry_id: int, user_id: int,
    ) -> bool:
        entry = await self.get_address_book_entry(db, entry_id, user_id)
        if entry is None:
            return False
        await db.delete(entry)
        await db.commit()
        return True

    async def total_income_by_currency(
        self,
        db: AsyncSession,
        user_id: int,
        account_types: list[AccountType] | None = None,
    ) -> dict[Currency, Decimal]:
        stmt = (
            select(Transaction.currency, func.sum(Transaction.amount).label("total_income"))
            .join(Account, Account.id == Transaction.account_id)
            .where(
                Transaction.user_id == user_id,
                Transaction.tx_type == TransactionType.INCOME,
            )
        )
        if account_types:
            stmt = stmt.where(Account.account_type.in_(account_types))
        
        stmt = stmt.group_by(Transaction.currency)
        rows = (await db.execute(stmt)).all()
        result: dict[Currency, Decimal] = {}
        for currency, total_income in rows:
            result[currency] = Decimal(total_income or 0)
        return result
