"""Regression tests for the shared-HTTP-client and off-loop chart-render
infrastructure introduced for responsiveness.

Both use asyncio.run() inside sync test bodies so they don't depend on a
pytest-asyncio mode being configured.
"""
import asyncio
import datetime as dt

from app.services.http_client import aclose_http_client, get_http_client
from app.services.report_service import ReportService


def test_http_client_is_reused_and_recreated_after_close() -> None:
    async def scenario() -> None:
        c1 = get_http_client()
        c2 = get_http_client()
        assert c1 is c2, "shared client must be reused across calls"
        assert not c1.is_closed

        await aclose_http_client()
        # After close, a fresh client is handed out (not the closed one).
        c3 = get_http_client()
        assert c3 is not c1
        assert not c3.is_closed
        await aclose_http_client()

    asyncio.run(scenario())


def test_currency_chart_renders_off_loop_to_png(tmp_path) -> None:
    """generate_currency_chart must produce a real PNG via the render pool
    without blocking — exercises the closure + _render_off_loop path."""
    rs = ReportService()
    rs.reports_dir = tmp_path  # don't litter the repo's reports/ dir

    prices = [
        (dt.datetime(2026, 7, 1, hour), 2.0 + hour * 0.01)
        for hour in range(24)
    ]

    path = asyncio.run(
        rs.generate_currency_chart(base="GRAM", target="USD", prices=prices, lang="ru")
    )

    assert path is not None
    assert path.exists()
    # A valid PNG starts with the 8-byte signature.
    assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_currency_chart_empty_prices_returns_none() -> None:
    rs = ReportService()
    path = asyncio.run(
        rs.generate_currency_chart(base="GRAM", target="USD", prices=[], lang="ru")
    )
    assert path is None


def test_keyed_lock_serializes_same_key() -> None:
    """Two tasks holding the same key must not overlap (the property the
    cheque/referral double-payout fixes rely on)."""
    from app.services.keyed_lock import keyed_lock

    async def scenario() -> None:
        active = 0
        max_overlap = 0

        async def worker() -> None:
            nonlocal active, max_overlap
            async with keyed_lock("k"):
                active += 1
                max_overlap = max(max_overlap, active)
                await asyncio.sleep(0.01)  # yield so an overlap would show
                active -= 1

        await asyncio.gather(*[worker() for _ in range(5)])
        assert max_overlap == 1, "same-key sections must run one at a time"

    asyncio.run(scenario())


def test_swap_rejects_nonpositive_min_out() -> None:
    """A zero/negative slippage floor would swap with on-chain limit=0 (no
    protection). execute_swap must refuse before doing any on-chain work."""
    from decimal import Decimal

    from app.services import swap_service

    async def scenario() -> None:
        for bad in (Decimal("0"), Decimal("-1")):
            try:
                await swap_service.execute_swap(
                    seed="x", from_address="UQ", from_symbol="TON",
                    to_symbol="USDT", amount_in=Decimal("10"),
                    fee_in=Decimal("1"), min_out=bad,
                )
            except swap_service.SwapError:
                continue  # expected
            raise AssertionError(f"min_out={bad} should have raised SwapError")

    asyncio.run(scenario())


def test_keyed_lock_different_keys_run_concurrently() -> None:
    from app.services.keyed_lock import keyed_lock

    async def scenario() -> None:
        active = 0
        max_overlap = 0

        async def worker(key: str) -> None:
            nonlocal active, max_overlap
            async with keyed_lock(key):
                active += 1
                max_overlap = max(max_overlap, active)
                await asyncio.sleep(0.01)
                active -= 1

        await asyncio.gather(*[worker(f"k{i}") for i in range(4)])
        assert max_overlap > 1, "distinct keys should not block each other"

    asyncio.run(scenario())
