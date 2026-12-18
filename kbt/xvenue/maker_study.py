"""Would a resting bid on Limitless, hedged on Polymarket when it fills, have made money? Replays the recorded
period. Reads only; places nothing.

    python -m kbt.xvenue.maker_study                 # fetch Limitless trades (cached), replay, print tables

The strategy replayed: keep a bid on each Limitless BTC 5m/15m outcome at the price where buying it and the
opposite outcome on Polymarket costs $1 - margin after Polymarket's taker fee, using Polymarket's book as seen
`quote_lag` seconds earlier (re-quoting isn't instant). A bid never crosses Limitless's own ask (it must rest).
Each trade by someone else on Limitless that would have gone through our price fills us (we assume we were
first in line at our price: optimistic), for up to `size` shares. `hedge_lag` seconds later we buy the same
number of the opposite outcome on Polymarket along its book; the hedge's real cost decides the P&L.

Limitless trades come from its public per-market feed (/markets/<slug>/events, taker's view: side 0 = buy).
A taker buying outcome k at price q would have matched our bid on the other outcome if our bid >= 1 - q; a
taker selling k at q would have matched our bid on k if our bid >= q. Limitless maker fee assumed 0.
Times: Limitless trade times and Polymarket book times are both the venues' server clocks.
"""
import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from kbt.xvenue.stream import unit_fee

ROOT = Path(__file__).resolve().parents[2] / "data" / "xvenue"
STREAM = ROOT / "stream"
CACHE = ROOT / "maker_study"
API = "https://api.limitless.exchange"
SERIES = ("btc-5min-price", "btc-15min-price")
OUR_WALLETS = {"0x0d54fd78b7d47a9b54edcd100afc22e6a9c66256"}


# ---------- data ----------

def btc_pairs():
    p = pd.read_csv(STREAM / "pairs.csv")
    lm = p[(p.venue == "limitless") & p.series.isin(SERIES)].drop_duplicates("slug")
    pm = p[p.venue == "polymarket"].drop_duplicates("group_key").set_index("group_key")
    lm = lm[lm.group_key.isin(pm.index)].copy()
    lm["pm_fee"] = lm.group_key.map(pm.fee)
    return lm[["slug", "series", "group_key", "pm_market", "flip", "open_ms", "close_ms", "pm_fee"]]


def _get(url, tries=4):
    for i in range(tries):
        try:
            r = requests.get(url, timeout=20)
            if r.status_code == 200:
                return r.json()
        except requests.RequestException:
            pass
        time.sleep(1 + 2 * i)
    return None


def fetch_trades(slug):
    """All trades of one Limitless market (cached as JSON): (token ids [outcome 0, 1], events)."""
    f = CACHE / "events" / f"{slug}.json"
    if f.exists():
        return json.loads(f.read_text())
    m = _get(f"{API}/markets/{slug}")
    if not m:
        return None
    toks = m.get("tokens") or {}
    ids = [str(toks.get("yes")), str(toks.get("no"))] if isinstance(toks, dict) else None
    if not ids or "None" in ids:
        ids = [str(x) for x in (m.get("positionIds") or [])][:2]
    events, page = [], 1
    while True:
        js = _get(f"{API}/markets/{slug}/events?page={page}&limit=100")
        if not js:
            return None
        events += js.get("events") or []
        if page >= (js.get("totalPages") or 1):
            break
        page += 1
    out = {"tokens": ids, "events": [{k: e.get(k) for k in ("createdAt", "side", "tokenId", "price", "matchedSize")}
                                     | {"account": ((e.get("profile") or {}).get("account") or "").lower()}
                                     for e in events]}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(out))
    return out


def limitless_trades(pairs, workers=4):
    rows = []
    with ThreadPoolExecutor(workers) as ex:
        for slug, res in zip(pairs.slug, ex.map(fetch_trades, pairs.slug)):
            if not res or len(res["tokens"]) != 2:
                continue
            idx = {t: i for i, t in enumerate(res["tokens"])}
            for e in res["events"]:
                k = idx.get(str(e["tokenId"]))
                if k is None or e["account"] in OUR_WALLETS:
                    continue
                rows.append({"slug": slug, "ts": int(pd.Timestamp(e["createdAt"]).value // 1_000_000),
                             "side": int(e["side"]), "outcome": k, "price": float(e["price"]),
                             "shares": int(e["matchedSize"]) / 1e6})
    return pd.DataFrame(rows)


LEVELS = 5
COLS = ["venue_ts_ms", "venue", "market_id"] + [f"{s}_{x}_{i}" for s in ("bid", "ask") for x in ("px", "sz")
                                                for i in range(1, LEVELS + 1)]


def books(ids, name, since_ms=None):
    """Recorded books (top 5 levels, YES terms) of these market ids, all days (cached as parquet). since_ms
    loads only rows from then on (light mode: much less memory)."""
    f = CACHE / f"{name}.parquet"
    if f.exists():
        filt = [("venue_ts_ms", ">=", since_ms)] if since_ms else None
        return pd.read_parquet(f, filters=filt)
    parts = []
    for p in sorted(STREAM.glob("*/books.csv.gz")):
        for ch in pd.read_csv(p, usecols=COLS, chunksize=2_000_000):
            ch = ch[ch.market_id.isin(ids)]
            if len(ch):
                parts.append(ch)
    out = pd.concat(parts).sort_values("venue_ts_ms").reset_index(drop=True)
    out.to_parquet(f)
    return out


# ---------- replay ----------

def side_asks(row, outcome):
    """Asks [(px, sz)] for buying `outcome` (0 = YES) from a YES-terms book row."""
    if outcome == 0:
        return [(row[f"ask_px_{i}"], row[f"ask_sz_{i}"]) for i in range(1, LEVELS + 1)
                if not np.isnan(row[f"ask_px_{i}"])]
    return [(round(1 - row[f"bid_px_{i}"], 10), row[f"bid_sz_{i}"]) for i in range(1, LEVELS + 1)
            if not np.isnan(row[f"bid_px_{i}"])]


def at(book, ts):
    """The book row in effect at server time ts (last update at or before ts), or None."""
    i = book.venue_ts_ms.searchsorted(ts, side="right") - 1
    return None if i < 0 else book.iloc[i]


def buy_cost(asks, shares, fee):
    """(dollars incl. Polymarket taker fee, shares bought) walking asks; depth beyond 5 levels not assumed."""
    left, usd = shares, 0.0
    for px, sz in asks:
        q = min(sz, left)
        usd += q * (px + (unit_fee("polymarket", px, fee) or 0.0))
        left -= q
        if left <= 1e-9:
            break
    return usd, shares - max(left, 0.0)


def split(books_df):
    """Books per market id, each sorted by time (split once, reused by every replay)."""
    return {k: g.reset_index(drop=True) for k, g in books_df.groupby("market_id")}


def replay(trades, pairs, pmb, lmb, margin=0.01, quote_lag=0.25, hedge_lag=0.5, size=25.0, max_age_s=5.0):
    """pmb / lmb: split() Polymarket and Limitless books."""
    info = pairs.set_index("slug")
    fills = []
    for t in trades.itertuples():
        pr = info.loc[t.slug]
        pb, lb = pmb.get(pr.pm_market), lmb.get(t.slug)
        if pb is None or lb is None:
            continue
        # which of our bids this trade would hit: a taker buy of k hits our bid on 1-k; a taker sell hits k
        j = 1 - t.outcome if t.side == 0 else t.outcome
        limit = 1 - t.price if t.side == 0 else t.price       # our bid must be at least this to be hit
        qrow = at(pb, t.ts - quote_lag * 1000)
        lrow = at(lb, t.ts - quote_lag * 1000)
        if qrow is None or t.ts - quote_lag * 1000 - qrow.venue_ts_ms > max_age_s * 1000:
            continue
        hedge_out = 1 - (j ^ int(pr.flip))                      # Polymarket outcome to buy against ours
        fee = json.loads(pr.pm_fee)
        asks = side_asks(qrow, hedge_out)
        if not asks:
            continue
        a = asks[0][0]
        bid = np.floor((1 - a - (unit_fee("polymarket", a, fee) or 0) - margin) * 1000 + 1e-9) / 1000
        if lrow is not None:                                    # must rest: stay under Limitless's ask
            lm_asks = side_asks(lrow, j)
            if lm_asks:
                bid = min(bid, round(lm_asks[0][0] - 0.001, 3))
        if bid <= 0.001 or bid < limit - 1e-9:
            continue
        q = min(size, t.shares)
        if q < 1:                                               # dust: under Polymarket's useful size
            continue
        hrow = at(pb, t.ts + hedge_lag * 1000)
        cost, got = buy_cost(side_asks(hrow, hedge_out), q, fee)
        planned, _ = buy_cost(asks, q, fee)
        fills.append({"slug": t.slug, "ts": t.ts, "series": pr.series, "shares": q, "bid": bid,
                      "pnl": got - q * bid - cost, "planned_pnl": q - q * bid - planned,
                      "hedged_frac": got / q, "s_to_close": (pr.close_ms - t.ts) / 1000})
    return pd.DataFrame(fills)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--size", type=float, default=25.0, help="our resting bid's size in shares")
    ap.add_argument("--hours", type=float, default=8.0,
                    help="light mode: replay only the last N hours of the recording (0 = all)")
    ap.add_argument("--margins", default="0,0.01,0.02,0.03",
                    help="comma-separated: how far under break-even the bid rests (dollars per share)")
    a = ap.parse_args(argv)
    pairs = btc_pairs()
    since = None
    if a.hours:
        since = int(pairs.close_ms.max() - a.hours * 3.6e6)
        pairs = pairs[pairs.close_ms > since]
    print(f"{len(pairs)} Limitless BTC markets in the recording; fetching their trades (cached)...")
    tr = limitless_trades(pairs)
    tr = tr[tr.ts.between(max(pairs.open_ms.min(), since or 0), pairs.close_ms.max())]
    hours = (tr.ts.max() - tr.ts.min()) / 3.6e6
    print(f"Limitless trades by others: {len(tr)} over {hours:.1f} h; {(tr.shares >= 1).sum()} of >= 1 share, "
          f"${(tr.shares * tr.price).sum():,.0f} traded")
    pm_df = books(set(pairs.pm_market), "pm_btc_books", since and since - 60_000)
    lm_df = books(set(pairs.slug), "lm_btc_books", since and since - 60_000)
    print(f"books: Polymarket {len(pm_df):,} rows, Limitless {len(lm_df):,} rows")
    pmb, lmb = split(pm_df[pm_df.market_id.isin(set(pairs.pm_market))]), split(lm_df[lm_df.market_id.isin(set(pairs.slug))])
    del pm_df, lm_df
    rows = []
    for margin in [float(x) for x in a.margins.split(",")]:
        for lag in (0.3, 0.5, 1.0):
            f = replay(tr, pairs, pmb, lmb, margin=margin, hedge_lag=lag, size=a.size)
            n = len(f)
            rows.append({"margin": margin, "hedge_lag_s": lag, "fills": n,
                         "shares": round(f.shares.sum(), 1) if n else 0,
                         "pnl": round(f.pnl.sum(), 2) if n else 0,
                         "if_hedged_at_quote": round(f.planned_pnl.sum(), 2) if n else 0,
                         "pnl_per_share": round(f.pnl.sum() / f.shares.sum(), 4) if n else None,
                         "losing_fills": f"{(f.pnl < 0).mean():.0%}" if n else "-",
                         "per_day": round(f.pnl.sum() / hours * 24, 2) if n else 0})
    print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
