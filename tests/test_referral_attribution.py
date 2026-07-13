"""Invariants the cheque-link referral attribution relies on.

The handler binds whoever taps a cheque link to the creator via
`ensure_referral_code(creator)` + `accept_referral(activator, code)`. These
tests pin the guarantees of those building blocks on a throwaway sqlite DB.
"""
import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import User
from app.services import referral_service


def _run(coro):
    return asyncio.run(coro)


async def _make_sessionmaker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return async_sessionmaker(bind=engine, expire_on_commit=False)


def test_tapping_link_binds_new_user_to_creator() -> None:
    async def scenario() -> None:
        Session = await _make_sessionmaker()
        async with Session() as db:
            creator = User(telegram_id=1, username="creator")
            activator = User(telegram_id=2, username="activator")
            db.add_all([creator, activator])
            await db.commit()

            code = await referral_service.ensure_referral_code(db, creator)
            ok = await referral_service.accept_referral(db, activator, code)

            assert ok is True
            assert activator.referred_by_user_id == creator.id

    _run(scenario())


def test_existing_referral_is_not_overwritten() -> None:
    async def scenario() -> None:
        Session = await _make_sessionmaker()
        async with Session() as db:
            first = User(telegram_id=1, username="first")
            second = User(telegram_id=2, username="second")
            activator = User(telegram_id=3, username="activator")
            db.add_all([first, second, activator])
            await db.commit()

            c1 = await referral_service.ensure_referral_code(db, first)
            assert await referral_service.accept_referral(db, activator, c1) is True

            c2 = await referral_service.ensure_referral_code(db, second)
            # Tapping a second creator's cheque must NOT re-bind them.
            assert await referral_service.accept_referral(db, activator, c2) is False
            assert activator.referred_by_user_id == first.id

    _run(scenario())


def test_self_referral_rejected() -> None:
    async def scenario() -> None:
        Session = await _make_sessionmaker()
        async with Session() as db:
            u = User(telegram_id=1, username="solo")
            db.add(u)
            await db.commit()
            code = await referral_service.ensure_referral_code(db, u)
            # Activating your own cheque must not make you your own referral.
            assert await referral_service.accept_referral(db, u, code) is False
            assert u.referred_by_user_id is None

    _run(scenario())
