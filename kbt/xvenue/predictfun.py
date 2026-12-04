"""Predict.fun (BNB Chain): markets, fills with the fee each taker paid, books.

Mainnet needs an API key in the `x-api-key` header, read from the environment variable
PREDICT_FUN_API_KEY (python-dotenv loads it from .env if present; nothing here prints it).
Get a key at https://developers.predict.fun. The testnet needs no key, has the same schema and
fake money: select it with set_network("testnet") or PREDICT_FUN_NETWORK=testnet.

Structure: a *category* (slug, e.g. "spy-updown-15m-1796845500") is the event and holds one or more
binary *markets* (integer id). Category slugs for recurring and sports events copy Polymarket's event
slugs, and markets list `polymarketConditionIds` when Predict.fun links them to Polymarket.

Market.market_id is the integer id as a string; Market.parent_id is the category slug. Start/end
times, the oracle and the up/down price feed live on the category, so they're copied onto the Market.
Prices, sizes and fees in trades are 18-decimal integers. Trade.fee is what the taker actually paid
(fees on buys are taken in shares and converted to $ at the fill price). Trade.fee_est is the full,
undiscounted fee: on testnet most fills paid exactly that, a few wallets paid 90 % or ~82 % of it.
"""
import os

from kbt.xvenue import fees
from kbt.xvenue.http import client, url, xcfg
from kbt.xvenue.models import Book, Market, Trade, flip_levels, iso_to_ms, sort_levels

VENUE = "predictfun"
KEY_ENV = "PREDICT_FUN_API_KEY"
WEI = 1e18
_network = os.environ.get("PREDICT_FUN_NETWORK", "mainnet")
_cat_cache = {}


class MissingKey(RuntimeError):
    pass


def set_network(name):
    """'mainnet' (needs a key) or 'testnet' (no key, fake money)."""
    global _network
    if name not in ("mainnet", "testnet"):
        raise ValueError(name)
    _network = name
    _cat_cache.clear()


def network():
    return _network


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
        raise MissingKey(f"set {KEY_ENV} (get a key at https://developers.predict.fun), "
                         "or call set_network('testnet')")
    return key


def has_key():
    try:
        api_key()
        return True
    except MissingKey:
        return False


def _c():
    if _network == "testnet":
        return client(VENUE)
    return client(VENUE, headers={"x-api-key": api_key()})


def _base():
    return url("predictfun_testnet" if _network == "testnet" else "predictfun")


def _data(js):
    return js.get("data", js) if isinstance(js, dict) else js


# ---------- parsing ----------

def parse_fee(m):
    bps = m.get("feeRateBps")
    return {"taker_bps": float(bps) if bps is not None else xcfg().predictfun_default_fee_bps,
            "exponent": m.get("feeExponent", 1), "maker_bps": m.get("makerFeeBps"),
            "from_api": bps is not None}


def _source(cat):
    ud = (cat.get("variantDetails") or {}).get("upDown") or {}
    if ud:
        return f"{(ud.get('priceFeedProvider') or '').lower()}:{ud.get('priceFeedSymbol')}:{ud.get('priceFeedId')}"
    return None     # resolutionProvider (e.g. THREE_PO) says who resolves, not where the answer comes from


def parse_market(m, cat=None):
    """Market dict (+ its category dict, optional) -> Market."""
    cat = cat or {}
    outs = sorted(m.get("outcomes") or [], key=lambda o: o.get("indexSet", 0))
    ext = {}
    pm = [c for c in m.get("polymarketConditionIds") or [] if c]
    if pm:
        ext["polymarket_condition"] = pm[0]
    if m.get("kalshiMarketTicker"):
        ext["kalshi"] = m["kalshiMarketTicker"]
    multi = len(cat.get("markets") or []) > 1
    title = m.get("question") or m.get("title") or str(m["id"])
    if multi and cat.get("title") and m.get("title"):
        title = f"{cat['title'].strip()} [{m['title'].strip()}]"
    return Market(
        venue=VENUE,
        market_id=str(m["id"]),
        title=title,
        slug=m.get("categorySlug"),
        condition_id=m.get("conditionId"),
        parent_id=m.get("categorySlug") or cat.get("slug"),
        parent_title=cat.get("title"),
        series=(cat.get("slug") or "").rsplit("-", 1)[0] if (cat.get("slug") or "").split("-")[-1].isdigit() else None,
        outcomes=[o.get("name") for o in outs],
        token_ids=[str(o.get("onChainId")) for o in outs],
        open_ts_ms=iso_to_ms(cat.get("startsAt")) or iso_to_ms(m.get("createdAt")),
        close_ts_ms=iso_to_ms(cat.get("endsAt")),
        status=m.get("tradingStatus") or m.get("status"),
        resolution_source=_source(cat),
        rules=m.get("description") or cat.get("description"),
        fee=parse_fee(m),
        external=ext,
        raw={**m, "_category": {k: v for k, v in cat.items() if k != "markets"}},
    )


def parse_trade(t, market):
    tk = t.get("taker") or {}
    oc = tk.get("outcome") or {}
    tok = str(oc.get("onChainId"))
    if tok in market.token_ids:
        outcome = market.token_ids.index(tok)
    else:
        outcome = {1: 0, 2: 1}.get(oc.get("indexSet"))
    price = int(t.get("priceExecuted") or tk.get("price") or 0) / WEI
    size = int(t.get("amountFilled") or tk.get("amount") or 0) / WEI
    f = tk.get("fee") or {}
    fee = None
    if f.get("amount") is not None:
        fee = int(f["amount"]) / WEI
        if f.get("type") == "SHARES":
            fee *= price            # fee taken in outcome shares -> $ at the fill price
    return Trade(
        venue=VENUE,
        market_id=str((t.get("market") or {}).get("id") or market.market_id),
        ts_ms=iso_to_ms(t.get("executedAt")),
        outcome=outcome,
        side={"Bid": "buy", "Ask": "sell"}.get(tk.get("quoteType")),
        price=price,
        size=size,
        fee=fee,
        fee_est=fees.taker_fee(VENUE, size, price, market.fee),
        trade_id=t.get("settlementId"),
        tx_hash=t.get("transactionHash"),
        raw=t,
    )


# ---------- markets ----------

def get_category(slug):
    if slug not in _cat_cache:
        _cat_cache[slug] = _data(_c().get(f"{_base()}/categories/{slug}"))
    return _cat_cache[slug]


def get_market(market_id):
    m = _data(_c().get(f"{_base()}/markets/{market_id}"))
    cat = get_category(m["categorySlug"]) if m.get("categorySlug") else None
    return parse_market(m, cat)


def iter_categories(max_pages=None, page_size=100, **params):
    """Raw categories (events), each with its markets. Pass status="OPEN" etc. as params."""
    q = {"first": page_size, **params}
    pages = 0
    while True:
        js = _c().get(f"{_base()}/categories", q)
        for c in _data(js) or []:
            _cat_cache[c["slug"]] = c
            yield c
        pages += 1
        cur = js.get("cursor") if isinstance(js, dict) else None
        if not cur or (max_pages and pages >= max_pages):
            return
        q["after"] = cur


def iter_markets(max_pages=None, page_size=100, **params):
    """Every market of every category iter_categories returns (with category times and oracle)."""
    for c in iter_categories(max_pages, page_size, **params):
        for m in c.get("markets") or []:
            yield parse_market(m, c)


# ---------- trades ----------

def iter_trades(market, since_ts_ms=None, max_pages=None, page_size=150):
    """Fills, newest first, one row per taker order, with the fee the taker paid."""
    q = {"first": page_size, "marketId": market.market_id}
    pages = 0
    while True:
        js = _c().get(f"{_base()}/orders/matches", q)
        for t in _data(js) or []:
            tr = parse_trade(t, market)
            if tr.market_id != market.market_id:
                continue
            if since_ts_ms is not None and tr.ts_ms < since_ts_ms:
                return
            yield tr
        pages += 1
        cur = js.get("cursor") if isinstance(js, dict) else None
        if not cur or (max_pages and pages >= max_pages):
            return
        q["after"] = cur


# ---------- books ----------

def get_book(market, outcome=0):
    """The API book is the first outcome's (Yes/Up); outcome=1 is derived from it."""
    js = _data(_c().get(f"{_base()}/markets/{market.market_id}/orderbook"))
    bids, asks = sort_levels(js.get("bids") or [], js.get("asks") or [])
    if outcome == 1:
        bids, asks = flip_levels(bids, asks)
    return Book(VENUE, market.market_id, outcome, bids, asks)
