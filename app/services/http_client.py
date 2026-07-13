"""
Shared httpx.AsyncClient with connection pooling / keep-alive.

Why: the codebase used to open an ephemeral `async with httpx.AsyncClient()`
on every outbound call (TonAPI, NBU, gift markets, …). Each one paid a fresh
TCP + TLS handshake — tens of wasted milliseconds per request, multiplied by
the steady stream of rate/balance fetches. A single long-lived client reuses
connections across all calls.

Usage:

    from app.services.http_client import get_http_client

    client = get_http_client()
    resp = await client.get(url, timeout=10)   # per-call timeout still works

Per-request `timeout=` overrides the client default, so callers keep their own
timeouts. The client is created lazily on first use (needs a running event loop)
and closed once on shutdown via `aclose_http_client()`.
"""
from __future__ import annotations

import httpx

# Pool sizing: the bot is a single process with a handful of concurrent
# outbound fan-outs (deposit notify loop, rate refresh, gift market lookups).
# These limits are generous for that load without holding sockets open forever.
_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)
# Default timeout; individual calls pass their own `timeout=` to override.
_DEFAULT_TIMEOUT = httpx.Timeout(15.0)

_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """Return the process-wide shared AsyncClient, creating it on first use."""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(limits=_LIMITS, timeout=_DEFAULT_TIMEOUT)
    return _client


async def aclose_http_client() -> None:
    """Close the shared client on shutdown. Safe to call when never created."""
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None
