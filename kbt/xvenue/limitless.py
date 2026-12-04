"""Limitless (Base): markets, public trades, books. No key needed.

Market.market_id is the slug (every REST route takes it). Recurring markets share a `stableSlug`
(e.g. "btc-15min-price"), used as Market.series. Markets mirrored from Polymarket say so:
metadata.externalProvider == "polymarket" and metadata.externalSlug is the Polymarket slug,
stored as Market.external["polymarket"].

Sizes and amounts in the API are 6-decimal integers (USDC / shares * 1e6). Trades don't carry the
fee paid; Trade.fee_est applies the new-venue formula (config.yaml xvenue.limitless_taker_rate).
"""
from kbt.xvenue import fees
from kbt.xvenue.http import client, url, xcfg
from kbt.xvenue.models import Book, Market, Trade, flip_levels, iso_to_ms, sort_levels

VENUE = "limitless"
SCALE = 1e6


def _c():
    return client(VENUE)


def parse_fee(m):
    md = m.get("metadata") or {}
    venue = m.get("venue") or {}
    if md.get("fee") is False:
        model = "none"
    elif venue.get("feeModule"):
        model = "new"
    else:
        model = "legacy"
    return {"model": model, "rate": xcfg().limitless_taker_rate,
            "fee_module_type": venue.get("feeModuleType"),
            "taker_delay_ms": (m.get("settings") or {}).get("takerDelayMs") or md.get("takerDelayMs")}


def _outcomes(m):
    md = m.get("metadata") or {}
    if "up or down" in (m.get("title") or "").lower():
        return ["Up", "Down"]
    if md.get("homeTeam") and md.get("awayTeam"):
        return [md["homeTeam"], md["awayTeam"]]   # sports: Yes = the home team wins
    return ["Yes", "No"]


def parse_market(m):
    md = m.get("metadata") or {}
    ext = {}
    if md.get("externalProvider") and md.get("externalSlug"):
        ext[md["externalProvider"]] = md["externalSlug"]
    if md.get("eventId") and m.get("automationType") == "sports":
        ext["polymarket_event"] = str(md["eventId"])       # sports markets carry Polymarket's event id
    tok = m.get("tokens") or {}
    oracle = m.get("priceOracleMetadata") or {}
    group = m.get("group") or {}
    return Market(
        venue=VENUE,
        market_id=m["slug"],
        title=m.get("title") or m.get("proxyTitle") or m["slug"],
        slug=m["slug"],
        condition_id=m.get("conditionId"),
        parent_id=m.get("groupSlug") or group.get("slug"),
        parent_title=group.get("title"),
        series=m.get("stableSlug"),
        outcomes=_outcomes(m),
        token_ids=[str(tok.get("yes", "")), str(tok.get("no", ""))],
        open_ts_ms=iso_to_ms(m.get("startAt")) or iso_to_ms(m.get("createdAt")),
        close_ts_ms=m.get("expirationTimestamp"),
        status=m.get("status"),
        resolution_source=oracle.get("chainlinkStreamUrl") or oracle.get("chartSource"),
        rules=m.get("description"),
        fee=parse_fee(m),
        external=ext,
        raw=m,
    )


def parse_trade(e, market):
    tok = str(e.get("tokenId"))
    outcome = market.token_ids.index(tok) if tok in market.token_ids else None
    size = float(e["matchedSize"]) / SCALE
    price = float(e["price"])
    return Trade(
        venue=VENUE,
        market_id=market.market_id,
        ts_ms=iso_to_ms(e["createdAt"]),
        outcome=outcome,
        side={0: "buy", 1: "sell"}.get(e.get("side")),
        price=price,
        size=size,
        fee=None,
        fee_est=fees.taker_fee(VENUE, size, price, market.fee),
        tx_hash=e.get("txHash"),
        raw=e,
    )


# ---------- markets ----------

def get_market(slug):
    """Market by slug or 0x address. A stableSlug resolves to the current instance."""
    return parse_market(_c().get(f"{url('limitless')}/markets/{slug}"))


def iter_markets(trade_type=None, category_id=None, sort_by=None, max_pages=None):
    """Active markets (limit 25 per page is the API maximum). trade_type: 'clob', 'amm', 'group'."""
    page = 1
    while True:
        js = _c().get(f"{url('limitless')}/markets/active",
                      {"page": page, "limit": 25, "tradeType": trade_type, "categoryId": category_id,
                       "sortBy": sort_by})
        data = js.get("data") or []
        for m in data:
            if m.get("marketType") == "group":
                for sub in m.get("markets") or []:
                    sub.setdefault("groupSlug", m.get("slug"))
                    sub.setdefault("group", {"slug": m.get("slug"), "title": m.get("title")})
                    if sub.get("slug"):
                        yield parse_market(sub)
            elif m.get("slug"):
                yield parse_market(m)
        if len(data) < 25 or (max_pages and page >= max_pages):
            return
        page += 1


# ---------- trades ----------

def iter_trades(market, since_ts_ms=None, max_pages=None, page_size=100):
    """Finalized CLOB fills, newest first (the API caches ~30 s)."""
    page = 1
    while True:
        js = _c().get(f"{url('limitless')}/markets/{market.market_id}/events", {"page": page, "limit": page_size})
        evs = js.get("events") or []
        for e in evs:
            if e.get("matchedSize") is None or e.get("price") is None:
                continue
            tr = parse_trade(e, market)
            if since_ts_ms is not None and tr.ts_ms < since_ts_ms:
                return
            yield tr
        if not evs or (max_pages and page >= max_pages):
            return
        page += 1


# ---------- books & prices ----------

def get_book(market, outcome=0):
    """The API book is the YES token's; outcome=1 returns the NO book derived from it."""
    js = _c().get(f"{url('limitless')}/markets/{market.market_id}/orderbook")
    bids, asks = sort_levels(((l["price"], l["size"] / SCALE) for l in js.get("bids") or []),
                             ((l["price"], l["size"] / SCALE) for l in js.get("asks") or []))
    if outcome == 1:
        bids, asks = flip_levels(bids, asks)
    return Book(VENUE, market.market_id, outcome, bids, asks)


def get_price_history(market, interval="1d"):
    """[(ts_ms, yes_price)]; interval is one of 5m, 1h, 6h, 1d, 1w, 1m, all."""
    js = _c().get(f"{url('limitless')}/markets/{market.market_id}/historical-price", {"interval": interval})
    rows = js if isinstance(js, list) else (js.get("prices") or js.get("data") or [])
    out = []
    for r in rows:
        for p in (r.get("prices") if isinstance(r, dict) and "prices" in r else [r]):
            ts, px = p.get("timestamp"), p.get("price")
            if ts is not None and px is not None:
                out.append((int(ts), float(px)))
    return out
