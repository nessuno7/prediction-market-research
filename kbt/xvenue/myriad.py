"""Myriad (BNB Chain and others): markets, order-book trades with the fee actually paid, books.

No key needed (30 requests per 10 s). Numeric ids are not unique even within one network (id 1237 on
BNB Chain is both an AMM market and an order-book market), so Market.market_id is the slug, which is.
The numeric id and network, which the trades and book routes take, are in Market.raw. Markets copied from other venues list them in `externalSources`,
stored as Market.external[provider] = external market id.

Order-book trades report `fees.total`, so Trade.fee is real; Trade.fee_est is the per-cent bps
curve from the market record, kept for comparison.
"""
from kbt.xvenue import fees
from kbt.xvenue.http import client, url
from kbt.xvenue.models import Book, Market, Trade, iso_to_ms, sort_levels

VENUE = "myriad"
WEI = 1e18


def _c():
    return client(VENUE)


def _ids(market):
    return int(market.raw["id"]), int(market.raw["networkId"])


def parse_fee(m):
    f = m.get("fees") or {}
    return {"model": m.get("tradingModel"), "taker_bps": f.get("taker_fee_bps"),
            "taker_bps_array": f.get("taker_fee_bps_array"), "maker_bps": f.get("maker_fee_bps")}


def parse_market(m):
    outs = sorted(m.get("outcomes") or [], key=lambda o: o.get("id", 0))
    ext = {s["providerName"]: str(s.get("externalMarketId"))
           for s in m.get("externalSources") or [] if s.get("providerName")}
    state = m.get("state")
    return Market(
        venue=VENUE,
        market_id=m["slug"],
        title=m.get("title") or "",
        slug=m.get("slug"),
        parent_id=str(m["eventId"]) if m.get("eventId") else None,
        outcomes=[o.get("title") for o in outs],
        token_ids=[str(o.get("tokenId")) for o in outs],
        open_ts_ms=iso_to_ms(m.get("publishedAt")),
        close_ts_ms=iso_to_ms(m.get("expiresAt")),
        status=state,
        resolution_source=m.get("resolutionSource"),
        rules=m.get("description"),
        fee=parse_fee(m),
        external=ext,
        raw=m,
    )


def parse_trade(t, market):
    price, size = float(t["price"]), float(t["amount"])
    reported = (t.get("fees") or {}).get("total")
    return Trade(
        venue=VENUE,
        market_id=market.market_id,
        ts_ms=int(t["timestamp"]) * 1000,
        outcome=int(t["outcome"]),
        side=t.get("side"),
        price=price,
        size=size,
        fee=float(reported) if reported is not None else None,
        fee_est=fees.taker_fee(VENUE, size, price, market.fee),
        tx_hash=t.get("txHash"),
        raw=t,
    )


# ---------- markets ----------

def get_market(slug):
    return parse_market(_c().get(f"{url('myriad')}/markets/{slug}"))


def iter_markets(state="open", trading_model="all", keyword=None, network_id=None, max_pages=None, page_size=100):
    """state: open, closed, resolved. trading_model: all, ob (order book), amm."""
    page = 1
    while True:
        js = _c().get(f"{url('myriad')}/markets",
                      {"trading_model": trading_model, "state": state, "keyword": keyword,
                       "network_id": network_id, "page": page, "limit": page_size})
        for m in js.get("data") or []:
            yield parse_market(m)
        pg = js.get("pagination") or {}
        if not pg.get("hasNext") or (max_pages and page >= max_pages):
            return
        page += 1


# ---------- trades ----------

def iter_trades(market, since_ts_ms=None, max_pages=None, page_size=200, outcome=None):
    """Order-book fills, newest first, with the fee each one paid. Each match appears as two rows
    with the same tx_hash (one per leg); the leg that paid a fee is the taker."""
    if market.raw.get("tradingModel") != "ob":
        return
    mid, net = _ids(market)
    page = 1
    while True:
        rows = _c().get(f"{url('myriad')}/markets/{mid}/trades",
                        {"network_id": net, "outcome": outcome, "limit": page_size, "page": page})
        rows = rows.get("data", []) if isinstance(rows, dict) else rows
        for t in rows:
            tr = parse_trade(t, market)
            if since_ts_ms is not None and tr.ts_ms < since_ts_ms:
                return
            yield tr
        if len(rows) < page_size or (max_pages and page >= max_pages):
            return
        page += 1


# ---------- books ----------

def get_book(market, outcome=0):
    mid, net = _ids(market)
    js = _c().get(f"{url('myriad')}/markets/{mid}/orderbook", {"network_id": net, "outcome": outcome})
    bids, asks = sort_levels(((int(p) / WEI, int(s) / WEI) for p, s in js.get("bids") or []),
                             ((int(p) / WEI, int(s) / WEI) for p, s in js.get("asks") or []))
    return Book(VENUE, market.market_id, outcome, bids, asks)
