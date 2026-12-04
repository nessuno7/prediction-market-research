"""Polymarket: Gamma (markets/events), Data API v2 (trades), CLOB (books). No key needed.

Market.market_id is the conditionId. A multi-outcome event ("When will Bitcoin hit $150k?") holds one
binary market per answer; Market.title joins the event title and the answer so it reads on its own.
Recurring markets (e.g. "btc-up-or-down-15m") belong to a series; Market.series is the series slug.

Trades don't carry the fee paid. Trade.fee_est applies the market's own feeSchedule.
"""
import json

from kbt.xvenue import fees
from kbt.xvenue.http import HTTPError, client, url
from kbt.xvenue.models import Book, Market, Trade, iso_to_ms, sort_levels

VENUE = "polymarket"


def _c():
    return client(VENUE)


def _json_list(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return []
    return list(v or [])


# ---------- parsing ----------

def parse_fee(m):
    fs = m.get("feeSchedule") or {}
    return {
        "enabled": bool(m.get("feesEnabled")),
        "rate": fs.get("rate"),
        "exponent": fs.get("exponent", 1),
        "taker_only": fs.get("takerOnly", True),
        "rebate_rate": fs.get("rebateRate"),
    }


def parse_market(m, event=None):
    """Gamma market dict (+ its parent event dict, optional) -> Market."""
    event = event or ((m.get("events") or [None])[0]) or {}
    multi = len(event.get("markets") or []) > 1
    question = m.get("question") or ""
    title = question
    if multi and m.get("groupItemTitle"):
        title = f"{event.get('title', '').strip()} [{m['groupItemTitle'].strip()}]"
    series = (event.get("series") or [{}])[0].get("slug") if event.get("series") else None
    return Market(
        venue=VENUE,
        market_id=m["conditionId"],
        title=title,
        slug=m.get("slug"),
        condition_id=m.get("conditionId"),
        parent_id=event.get("slug"),
        parent_title=event.get("title"),
        series=series,
        outcomes=_json_list(m.get("outcomes")),
        token_ids=[str(t) for t in _json_list(m.get("clobTokenIds"))],
        open_ts_ms=iso_to_ms(m.get("eventStartTime") or event.get("startTime") or m.get("startDate")),
        close_ts_ms=iso_to_ms(m.get("endDate")),
        status="closed" if m.get("closed") else ("open" if m.get("active") else "inactive"),
        resolution_source=m.get("resolutionSource") or event.get("resolutionSource") or None,
        rules=m.get("description"),
        fee=parse_fee(m),
        raw={**m, "_series": {k: (event.get("series") or [{}])[0].get(k) for k in ("slug", "recurrence", "title")},
             "_event_tags": [x.get("slug") for x in event.get("tags") or []]},
    )


def parse_trade(t, market):
    price, size = float(t["price"]), float(t["size"])
    try:
        outcome = market.token_ids.index(str(t.get("token_id")))
    except ValueError:
        outcome = int(t.get("outcome_index", 0)) if int(t.get("outcome_index", 0)) in (0, 1) else None
    return Trade(
        venue=VENUE,
        market_id=t.get("condition_id") or market.market_id,
        ts_ms=int(t["timestamp"]) * 1000,
        outcome=outcome,
        side=(t.get("side") or "").lower() or None,
        price=price,
        size=size,
        fee=None,
        fee_est=fees.taker_fee(VENUE, size, price, market.fee),
        tx_hash=t.get("transaction_hash"),
        raw=t,
    )


# ---------- markets ----------

def get_event(slug):
    return _c().get(f"{url('polymarket_gamma')}/events/slug/{slug}")


def get_market(key):
    """Market by market slug, event slug (single-market events) or conditionId (0x...)."""
    gamma = url("polymarket_gamma")
    if key.startswith("0x"):
        ms = _c().get(f"{gamma}/markets/keyset", {"condition_ids": key, "closed": "any"}).get("markets") or []
        if not ms:
            raise KeyError(f"no Polymarket market with conditionId {key}")
        raw = ms[0]
    else:
        try:
            ev = get_event(key)
            ms = ev.get("markets") or []
            hit = [m for m in ms if m.get("slug") == key] or (ms if len(ms) == 1 else [])
            if hit:
                return parse_market(hit[0], ev)
        except HTTPError as e:
            if e.status != 404:
                raise
        raw = _c().get(f"{gamma}/markets/slug/{key}")
    ev_slug = ((raw.get("events") or [{}])[0]).get("slug")
    ev = get_event(ev_slug) if ev_slug else None
    return parse_market(raw, ev)


def get_event_by_id(event_id):
    return _c().get(f"{url('polymarket_gamma')}/events/{event_id}")


def get_market_by_gamma_id(gamma_id):
    """Market by Gamma's numeric market id (what Myriad's externalSources publish)."""
    raw = _c().get(f"{url('polymarket_gamma')}/markets/{gamma_id}")
    ev_slug = ((raw.get("events") or [{}])[0]).get("slug")
    return parse_market(raw, get_event(ev_slug) if ev_slug else None)


def iter_events(closed=False, series_slug=None, tag_slug=None, page_size=100, max_pages=None, **params):
    """Raw Gamma events, keyset-paged. closed: False (open), True, or "any"."""
    q = {"limit": page_size, "series_slug": series_slug, "tag_slug": tag_slug,
         "closed": "any" if closed == "any" else str(bool(closed)).lower(), **params}
    pages = 0
    while True:
        js = _c().get(f"{url('polymarket_gamma')}/events/keyset", q)
        for ev in js.get("events") or []:
            yield ev
        pages += 1
        cur = js.get("next_cursor")
        if not cur or (max_pages and pages >= max_pages):
            return
        q["after_cursor"] = cur


def iter_markets(closed=False, series_slug=None, tag_slug=None, page_size=100, max_pages=None, **params):
    """Every binary market inside the events iter_events returns."""
    for ev in iter_events(closed, series_slug, tag_slug, page_size, max_pages, **params):
        for m in ev.get("markets") or []:
            if m.get("conditionId"):
                yield parse_market(m, ev)


def get_series(slug):
    js = _c().get(f"{url('polymarket_gamma')}/series", {"slug": slug})
    return js[0] if js else None


# ---------- trades ----------

def iter_trades(market, since_ts_ms=None, max_pages=None, page_size=1000, taker_only=True):
    """Fills for one market, newest first. taker_only=True gives one row per taker fill (the
    side that pays the fee); False also returns the maker legs. Tiny fills are not filtered out."""
    q = {"condition": market.market_id, "limit": page_size, "taker_only": str(taker_only).lower(),
         "filter_type": "CASH", "filter_amount": 0}
    pages = 0
    while True:
        js = _c().get(f"{url('polymarket_data')}/v2/trades", q)
        for t in js.get("data") or []:
            tr = parse_trade(t, market)
            if since_ts_ms is not None and tr.ts_ms < since_ts_ms:
                return
            yield tr
        pages += 1
        cur = (js.get("pagination") or {}).get("next_cursor")
        if not cur or (max_pages and pages >= max_pages):
            return
        q["cursor"] = cur


# ---------- books & prices ----------

def get_book(market, outcome=0):
    tok = market.token_ids[outcome]
    js = _c().get(f"{url('polymarket_clob')}/book", {"token_id": tok})
    bids, asks = sort_levels(((l["price"], l["size"]) for l in js.get("bids") or []),
                             ((l["price"], l["size"]) for l in js.get("asks") or []))
    ts = js.get("timestamp")
    return Book(VENUE, market.market_id, outcome, bids, asks, int(ts) if ts else None)


def get_books(markets, chunk=100):
    """Books for both outcomes of every market, from batched POST /books calls: [Book, ...]."""
    want = {tok: (m, i) for m in markets for i, tok in enumerate(m.token_ids) if tok}
    toks = list(want)
    out = []
    for k in range(0, len(toks), chunk):
        js = _c().post(f"{url('polymarket_clob')}/books", [{"token_id": t} for t in toks[k:k + chunk]])
        for b in js or []:
            hit = want.get(str(b.get("asset_id")))
            if not hit:
                continue
            bids, asks = sort_levels(((l["price"], l["size"]) for l in b.get("bids") or []),
                                     ((l["price"], l["size"]) for l in b.get("asks") or []))
            ts = b.get("timestamp")
            out.append(Book(VENUE, hit[0].market_id, hit[1], bids, asks, int(ts) if ts else None))
    return out


def get_price_history(market, outcome=0, interval="1d", bucket_seconds=60, **params):
    """[(ts_ms, price)] from Data API v2 /prices-history."""
    js = _c().get(f"{url('polymarket_data')}/v2/prices-history",
                  {"token_id": market.token_ids[outcome], "interval": interval,
                   "bucket_seconds": bucket_seconds, **params})
    return [(int(p["timestamp"]) * 1000, float(p["price"])) for p in js.get("data") or []]


def get_fee_rate_bps(market, outcome=0):
    """CLOB's base_fee for the token (bps), as returned by GET /fee-rate."""
    return _c().get(f"{url('polymarket_clob')}/fee-rate", {"token_id": market.token_ids[outcome]}).get("base_fee")
