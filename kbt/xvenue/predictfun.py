"""Predict.fun (BNB Chain). Mainnet REST needs an API key in the `x-api-key` header.

The key is read from the environment variable PREDICT_FUN_API_KEY (python-dotenv loads it from .env
if present). Nothing here prints or logs it. Get a key at https://developers.predict.fun.

Market.market_id is the integer market id as a string; Market.series is the seriesSlug.
Written from the docs (dev.predict.fun) and NOT yet tested against the live API: no key was
available when it was written. Check field names on first use.
"""
import os

from kbt.xvenue import fees
from kbt.xvenue.http import client, url, xcfg
from kbt.xvenue.models import Book, Market, Trade, iso_to_ms, sort_levels

VENUE = "predictfun"
KEY_ENV = "PREDICT_FUN_API_KEY"


class MissingKey(RuntimeError):
    pass


def api_key():
    key = os.environ.get(KEY_ENV)
    if not key:
        try:
            from dotenv import load_dotenv

            load_dotenv()
            key = os.environ.get(KEY_ENV)
        except ImportError:
            pass
    if not key:
        raise MissingKey(f"set {KEY_ENV} (get a key at https://developers.predict.fun)")
    return key


def has_key():
    try:
        api_key()
        return True
    except MissingKey:
        return False


def _c():
    return client(VENUE, headers={"x-api-key": api_key()})


def _data(js):
    return js.get("data", js) if isinstance(js, dict) else js


def _ts_ms(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v if v > 1e12 else v * 1000)
    return iso_to_ms(v)


def parse_market(m):
    outs = m.get("outcomes") or []
    bps = m.get("feeRateBps")
    return Market(
        venue=VENUE,
        market_id=str(m["id"]),
        title=m.get("question") or m.get("title") or str(m["id"]),
        slug=m.get("slug"),
        condition_id=m.get("conditionId"),
        parent_id=m.get("categorySlug"),
        parent_title=m.get("title") if m.get("question") else None,
        series=m.get("seriesSlug"),
        outcomes=[o.get("name") for o in outs],
        token_ids=[str(o.get("onChainId") or o.get("tokenId") or o.get("indexSet")) for o in outs],
        open_ts_ms=_ts_ms(m.get("createdAt") or m.get("startTime")),
        close_ts_ms=_ts_ms(m.get("endTime") or m.get("resolutionTime")),
        status=m.get("status") or m.get("tradingStatus"),
        resolution_source=m.get("resolutionSource"),
        rules=m.get("description"),
        fee={"taker_bps": float(bps) if bps is not None else xcfg().predictfun_default_fee_bps,
             "maker_bps": m.get("makerFeeBps"), "from_api": bps is not None},
        raw=m,
    )


def parse_trade(t, market):
    price = float(t.get("price") or t.get("priceDecimal") or 0)
    size = float(t.get("amount") or t.get("shares") or t.get("quantity") or 0)
    if size > 1e9:        # wei-style integer amounts
        size /= 1e18
    if price > 1:
        price /= 1e18
    oi = t.get("outcomeIndex", t.get("outcome"))
    return Trade(
        venue=VENUE,
        market_id=str(t.get("marketId") or market.market_id),
        ts_ms=_ts_ms(t.get("executedAt") or t.get("createdAt") or t.get("timestamp")),
        outcome=int(oi) if isinstance(oi, (int, str)) and str(oi).isdigit() else None,
        side=(str(t.get("side") or t.get("quoteType") or "").lower() or None),
        price=price,
        size=size,
        fee=float(t["fee"]) if t.get("fee") is not None else None,
        fee_est=fees.taker_fee(VENUE, size, price, market.fee),
        trade_id=str(t.get("id")) if t.get("id") is not None else None,
        tx_hash=t.get("transactionHash") or t.get("txHash"),
        raw=t,
    )


def get_market(market_id):
    return parse_market(_data(_c().get(f"{url('predictfun')}/markets/{market_id}", {"includeStats": "true"})))


def iter_markets(max_pages=None, page_size=100, **params):
    q = {"first": page_size, **params}
    pages = 0
    while True:
        js = _c().get(f"{url('predictfun')}/markets", q)
        for m in _data(js) or []:
            yield parse_market(m)
        pages += 1
        cur = js.get("cursor") if isinstance(js, dict) else None
        if not cur or (max_pages and pages >= max_pages):
            return
        q["after"] = cur


def iter_trades(market, since_ts_ms=None, max_pages=None, page_size=150):
    q = {"first": page_size, "marketId": market.market_id}
    pages = 0
    while True:
        js = _c().get(f"{url('predictfun')}/orders/matches", q)
        for t in _data(js) or []:
            tr = parse_trade(t, market)
            if since_ts_ms is not None and tr.ts_ms is not None and tr.ts_ms < since_ts_ms:
                return
            yield tr
        pages += 1
        cur = js.get("cursor") if isinstance(js, dict) else None
        if not cur or (max_pages and pages >= max_pages):
            return
        q["after"] = cur


def get_book(market, outcome=0):
    js = _data(_c().get(f"{url('predictfun')}/markets/{market.market_id}/orderbook"))
    bids, asks = sort_levels(js.get("bids") or [], js.get("asks") or [])
    if outcome == 1:
        from kbt.xvenue.models import flip_levels

        bids, asks = flip_levels(bids, asks)
    return Book(VENUE, market.market_id, outcome, bids, asks)
