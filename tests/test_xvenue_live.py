"""Live checks of kbt.xvenue against the real public APIs. Skipped unless XV_LIVE=1:

    set XV_LIVE=1 && pytest -q tests/test_xvenue_live.py        (cmd)
    $env:XV_LIVE=1; pytest -q tests/test_xvenue_live.py          (PowerShell)

They pick the most recent finished BTC 15-minute market on each venue, so they need markets to exist.
"""
import os
import time

import pytest

from kbt.xvenue import kalshi, limitless, myriad, polymarket, predictfun

pytestmark = pytest.mark.skipif(os.environ.get("XV_LIVE") != "1", reason="set XV_LIVE=1 to hit live APIs")

NOW = int(time.time())
LAST_START = NOW - NOW % 900 - 900          # start of the last finished 15-minute window
CUR_START = LAST_START + 900


def _check_trades(trades, market):
    assert trades, f"no trades for {market.venue} {market.market_id}"
    ts = [t.ts_ms for t in trades]
    assert ts == sorted(ts, reverse=True), "trades must come newest first"
    for t in trades:
        assert t.market_id == market.market_id
        assert 0 < t.price < 1 and t.size > 0 and t.outcome in (0, 1)
        assert t.fee_est is None or t.fee_est >= 0


def _check_book(book):
    if book.bids and book.asks:
        assert book.best_bid < book.best_ask
    assert all(a[0] >= b[0] for a, b in zip(book.bids, book.bids[1:]))
    assert all(a[0] <= b[0] for a, b in zip(book.asks, book.asks[1:]))


def test_polymarket_btc15m():
    m = polymarket.get_market(f"btc-updown-15m-{LAST_START}")
    assert m.series == "btc-up-or-down-15m" and m.outcomes == ["Up", "Down"] and len(m.token_ids) == 2
    assert m.close_ts_ms - m.open_ts_ms == 900_000 and m.open_ts_ms == LAST_START * 1000
    assert m.fee["enabled"] and m.fee["rate"] is not None
    assert polymarket.get_market(m.market_id).slug == m.slug          # lookup by conditionId
    trades = list(polymarket.iter_trades(m, max_pages=2, page_size=50))
    _check_trades(trades, m)
    assert all(t.fee_est > 0 for t in trades)
    assert all(m.open_ts_ms - 3_600_000 <= t.ts_ms <= m.close_ts_ms + 600_000 for t in trades)
    cutoff = trades[len(trades) // 2].ts_ms
    assert all(t.ts_ms >= cutoff for t in polymarket.iter_trades(m, since_ts_ms=cutoff, page_size=50))
    _check_book(polymarket.get_book(polymarket.get_market(f"btc-updown-15m-{CUR_START}"), 0))
    series = list(polymarket.iter_markets(series_slug="btc-up-or-down-15m", max_pages=1, page_size=5))
    assert series and all(x.series == "btc-up-or-down-15m" for x in series)


def test_limitless_btc15m_links_to_polymarket():
    m = limitless.get_market(f"btc-up-or-down-15-min-{CUR_START}")
    assert m.series == "btc-15min-price" and m.fee["model"] == "new"
    assert m.external.get("polymarket") == f"btc-updown-15m-{CUR_START}"
    pm = polymarket.get_market(m.external["polymarket"])
    assert pm.open_ts_ms == m.open_ts_ms and pm.close_ts_ms == m.close_ts_ms
    last = limitless.get_market(f"btc-up-or-down-15-min-{LAST_START}")
    _check_trades(list(limitless.iter_trades(last, max_pages=1, page_size=50)), last)
    for o in (0, 1):
        _check_book(limitless.get_book(m, o))
    assert any(x.series == "btc-15min-price" for x in limitless.iter_markets(trade_type="clob", max_pages=2))


def test_myriad_trades_report_fees_matching_formula():
    m = myriad.get_market("will-microstrategy-hold-over-1m-btc-before-2027")
    trades = list(myriad.iter_trades(m, max_pages=1, page_size=100))
    _check_trades(trades, m)
    paid = [t for t in trades if t.fee and t.fee > 0]
    assert paid, "expected some fills with a reported fee"
    for t in paid:
        assert t.fee == pytest.approx(t.fee_est, rel=1e-3, abs=1e-8)
    _check_book(myriad.get_book(m, 0))
    assert len({x.market_id for x in myriad.iter_markets(max_pages=1)}) > 0


def test_kalshi_btc15m():
    ms = list(kalshi.iter_markets("KXBTC15M", status="settled", max_pages=1, page_size=20))
    closed = [x for x in ms if x.close_ts_ms and x.close_ts_ms <= NOW * 1000]
    assert closed, "no finished KXBTC15M market in the first page"
    m = max(closed, key=lambda x: x.close_ts_ms)
    assert m.series == "KXBTC15M" and m.close_ts_ms - m.open_ts_ms == 900_000
    _check_trades(list(kalshi.iter_trades(m, max_pages=1, page_size=100)), m)
    _check_book(kalshi.get_book(m, 0))


@pytest.mark.skipif(not predictfun.has_key(), reason="PREDICT_FUN_API_KEY not set")
def test_predictfun_markets_and_trades():
    ms = list(predictfun.iter_markets(max_pages=1, page_size=10))
    assert ms
    m = ms[0]
    assert m.fee["taker_bps"] >= 0
    list(predictfun.iter_trades(m, max_pages=1, page_size=20))
