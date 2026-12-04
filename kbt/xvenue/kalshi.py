"""Kalshi through its public (unsigned) market-data routes, in the same shape as the other venues.

Market.market_id is the ticker; Market.series is the series ticker (e.g. KXBTC15M). Trades don't carry
fees; Trade.fee_est uses kbt.fees (config.yaml `fees`) times the series' fee_multiplier.

Kalshi prints each fill from the taker's side: taker_side "yes" = taker bought YES at yes_price,
"no" = taker bought NO at no_price. Trade.side is therefore always "buy" of Trade.outcome.
"""
from kbt.xvenue import fees
from kbt.xvenue.http import client, url
from kbt.xvenue.models import Book, Market, Trade, iso_to_ms, sort_levels

VENUE = "kalshi"
_series_cache = {}


def _c():
    return client(VENUE)


def get_series(series_ticker):
    if series_ticker not in _series_cache:
        _series_cache[series_ticker] = _c().get(f"{url('kalshi')}/series/{series_ticker}").get("series") or {}
    return _series_cache[series_ticker]


def _num(v):
    return float(v) if v not in (None, "") else None


def parse_market(m, series=None):
    series = series or {}
    st = m.get("series_ticker") or series.get("ticker") or m.get("event_ticker", "").split("-")[0]
    return Market(
        venue=VENUE,
        market_id=m["ticker"],
        title=m.get("title") or m.get("yes_sub_title") or m["ticker"],
        slug=m["ticker"],
        parent_id=m.get("event_ticker"),
        series=st,
        outcomes=["Yes", "No"],
        token_ids=[m["ticker"] + ":yes", m["ticker"] + ":no"],
        open_ts_ms=iso_to_ms(m.get("open_time")),
        close_ts_ms=iso_to_ms(m.get("close_time")),
        status=m.get("status"),
        resolution_source=(series.get("settlement_sources") or [{}])[0].get("url") if series else None,
        rules=m.get("rules_primary"),
        fee={"multiplier": float(series.get("fee_multiplier", 1) or 1), "type": series.get("fee_type")},
        raw=m,
    )


def parse_trade(t, market):
    side = t.get("taker_outcome_side") or t.get("taker_side")
    outcome = 0 if side == "yes" else 1
    price = _num(t.get("yes_price_dollars") if outcome == 0 else t.get("no_price_dollars"))
    size = _num(t.get("count_fp")) or float(t.get("count", 0))
    return Trade(
        venue=VENUE,
        market_id=t["ticker"],
        ts_ms=iso_to_ms(t["created_time"]),
        outcome=outcome,
        side="buy",
        price=price,
        size=size,
        fee=None,
        fee_est=fees.taker_fee(VENUE, size, price, market.fee),
        trade_id=t.get("trade_id"),
        raw=t,
    )


# ---------- markets ----------

def get_market(ticker):
    m = _c().get(f"{url('kalshi')}/markets/{ticker}")["market"]
    st = m.get("series_ticker") or m.get("event_ticker", "").split("-")[0]
    return parse_market(m, get_series(st) if st else None)


def iter_markets(series_ticker=None, status="open", event_ticker=None, max_pages=None, page_size=1000, **params):
    """status: unopened, open, closed, settled (None = all)."""
    series = get_series(series_ticker) if series_ticker else None
    q = {"series_ticker": series_ticker, "status": status, "event_ticker": event_ticker,
         "limit": page_size, **params}
    pages = 0
    while True:
        js = _c().get(f"{url('kalshi')}/markets", q)
        for m in js.get("markets") or []:
            s = series or (get_series(m["event_ticker"].split("-")[0]) if m.get("event_ticker") else None)
            yield parse_market(m, s)
        pages += 1
        cur = js.get("cursor")
        if not cur or (max_pages and pages >= max_pages):
            return
        q["cursor"] = cur


# ---------- trades ----------

def iter_trades(market, since_ts_ms=None, max_pages=None, page_size=1000):
    q = {"ticker": market.market_id, "limit": page_size,
         "min_ts": since_ts_ms // 1000 if since_ts_ms is not None else None}
    pages = 0
    while True:
        js = _c().get(f"{url('kalshi')}/markets/trades", q)
        for t in js.get("trades") or []:
            tr = parse_trade(t, market)
            if since_ts_ms is not None and tr.ts_ms < since_ts_ms:
                return
            yield tr
        pages += 1
        cur = js.get("cursor")
        if not cur or (max_pages and pages >= max_pages):
            return
        q["cursor"] = cur


# ---------- books ----------

def get_book(market, outcome=0):
    """Kalshi lists bids only, per side. YES asks are 1 - NO bids, and vice versa."""
    ob = _c().get(f"{url('kalshi')}/markets/{market.market_id}/orderbook").get("orderbook_fp") or {}
    yes = [(float(p), float(s)) for p, s in ob.get("yes_dollars") or []]
    no = [(float(p), float(s)) for p, s in ob.get("no_dollars") or []]
    mine, other = (yes, no) if outcome == 0 else (no, yes)
    bids, asks = sort_levels(mine, [(round(1 - p, 10), s) for p, s in other])
    return Book(VENUE, market.market_id, outcome, bids, asks)
