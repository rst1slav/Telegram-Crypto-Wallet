"""
Per-key in-process async locks — serialize concurrent handlers that operate on
the same logical resource (a cheque, a user's referral balance, …).

The bot runs as a single process (long-polling, and webhook mode is
single-worker too), so an in-process lock is sufficient to prevent the
classic check-then-act races where two rapid taps both pass a balance/quota
check and each trigger a payout. If the deployment ever becomes multi-process,
these must be backed by a DB-level guard (row lock / unique constraint) instead.

Usage:

    from app.services.keyed_lock import keyed_lock

    async with keyed_lock(f"cheque:{slug}"):
        ...  # only one task per slug runs this block at a time
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

# One Lock per distinct key. Keys are bounded by the number of users/cheques,
# so the dict stays small; we intentionally don't prune to avoid the races that
# come with deleting a lock another task may be about to await.
_locks: dict[str, asyncio.Lock] = {}
_registry_guard = asyncio.Lock()


@asynccontextmanager
async def keyed_lock(key: str):
    async with _registry_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = asyncio.Lock()
    async with lock:
        yield
