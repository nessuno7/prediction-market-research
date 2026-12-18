"""Does buying the dip pay on Polymarket's BTC Up/Down 1h and 4h markets? Replays past markets from their
1-minute price history. Reads only; places nothing.

    python -m kbt.xvenue.dip_study --days 30

For each market and each side (Up, and Down = 1 - Up):
  threshold rule: buy the first time the side's price is <= ENTRY (with at least a quarter of the window
                  left), then sell the first time it reaches TARGET, else hold to the result.
  z-score rule:   buy when the price is >= 2 standard deviations under its rolling mean (window: a quarter of
                  the market), then sell when it gets back to that mean, else hold to the result.
One trade per side per market. Costs: the 1% taker fee both ways and 1 cent of slippage each way (the
history is a 1-minute price, not the book). If prices are fair, every rule averages a small loss (the costs);
a real edge shows as a positive average that holds in both halves of the period.
"""
import argparse
import asyncio
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from kbt.xvenue.stream import unit_fee

GAMMA = "https://gamma-api.polymarket.com"
CACHE = Path(__file__).resolve().parents[2] / "data" / "xvenue" / "dips"
SERIES = {"1h": (3600, 0), "4h": (14400, 3600)}          # window length, start offset mod length (UTC)
SLIP = 0.01


# ---------- data ----------

async def _history(token, start, end):
    from polymarket import AsyncPublicClient
    async with AsyncPublicClient() as c:
        pg = await c.list_price_history(asset_id=token, start=start, end=end, bucket_seconds=60).first_page()
        return [(int(p.timestamp.timestamp()), float(p.price)) for p in pg.items]


def fetch(series, start):
    """One past market: {"slug", "start", "end", "up_won", "fee", "prices": [(ts, up price)]} or None (cached)."""
    length, _ = SERIES[series]
    slug = f"btc-updown-{series}-{start}"
    f = CACHE / series / f"{slug}.json"
    if f.exists():
        d = json.loads(f.read_text())
        return d or None
    for i in range(3):
        try:
            ev = requests.get(f"{GAMMA}/events", params={"slug": slug}, timeout=20).json()
            break
        except Exception:
            time.sleep(2 + 2 * i)
    else:
        return None
    d = {}
    if ev:
        m = ev[0]["markets"][0]
        prices = json.loads(m.get("outcomePrices") or "[]")
        if m.get("closed") and prices in (["1", "0"], ["0", "1"]):
            tok = json.loads(m["clobTokenIds"])[0]
            fs = m.get("feeSchedule") or {}
            try:
                hist = asyncio.run(_history(tok, start, start + length))
            except Exception:
                return None
            d = {"slug": slug, "start": start, "end": start + length, "up_won": prices == ["1", "0"],
                 "fee": {"enabled": bool(m.get("feesEnabled")), "rate": fs.get("rate", 0),
                         "exponent": fs.get("exponent", 1), "taker_only": True},
                 "prices": [(t, p) for t, p in hist if start <= t < start + length]}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(d))
    return d or None


def markets(series, days, workers=4):
    length, off = SERIES[series]
    now = int(time.time())
    last = ((now - off) // length) * length + off - length      # latest window that has ended
    starts = list(range(last, last - int(days * 86400), -length))
    with ThreadPoolExecutor(workers) as ex:
        return [m for m in ex.map(lambda s: fetch(series, s), starts) if m and len(m["prices"]) >= 10]


# ---------- rules ----------

def _fee(px, fee):
    return unit_fee("polymarket", px, fee) or 0.0


def trade_pnl(q, i, j, won, fee):
    """P&L per share buying at bar i (side price q) and selling at bar j, or holding to the result if j is None."""
    buy = min(0.99, q[i] + SLIP)
    pnl = -buy - _fee(buy, fee)
    if j is None:
        return pnl + (1.0 if won else 0.0), buy
    sell = max(0.01, q[j] - SLIP)
    return pnl + sell - _fee(sell, fee), buy


def threshold(q, won, fee, entry, target):
    n = len(q)
    last_entry = int(n * 0.75)
    for i in range(1, last_entry):
        if q[i] <= entry:
            j = next((k for k in range(i + 1, n) if q[k] >= target), None)
            return trade_pnl(q, i, j, won, fee) + (j is not None,)
    return None


def zscore(q, won, fee, z_entry=-2.0, min_std=0.02):
    n = len(q)
    w = max(5, n // 4)
    s = pd.Series(q)
    mu, sd = s.rolling(w).mean().to_numpy(), s.rolling(w).std().to_numpy()
    for i in range(w, int(n * 0.75)):
        if sd[i] > min_std and (q[i] - mu[i]) / sd[i] <= z_entry and q[i] > 0.05:
            j = next((k for k in range(i + 1, n) if q[k] >= mu[i]), None)
            return trade_pnl(q, i, j, won, fee) + (j is not None,)
    return None


def simulate(ms, rule, **kw):
    rows = []
    for m in ms:
        up = np.array([p for _, p in m["prices"]], dtype=float)
        for side, q, won in (("up", up, m["up_won"]), ("down", 1 - up, not m["up_won"])):
            r = rule(q, won, m["fee"], **kw)
            if r:
                pnl, cost, sold = r
                rows.append({"start": m["start"], "side": side, "pnl": pnl, "cost": cost, "sold": sold})
    return pd.DataFrame(rows)


def summarize(df):
    if df.empty:
        return {"trades": 0}
    mid = df.start.median()
    a, b = df[df.start < mid], df[df.start >= mid]
    se = df.pnl.std(ddof=1) / math.sqrt(len(df)) if len(df) > 1 else float("nan")
    return {"trades": len(df), "hit_target": f"{df.sold.mean():.0%}",
            "avg_pnl_per_share": round(df.pnl.mean(), 4), "return_per_$": f"{df.pnl.sum() / df.cost.sum():+.1%}",
            "t_stat": round(df.pnl.mean() / se, 2) if se == se and se > 0 else None,
            "first_half": round(a.pnl.mean(), 4) if len(a) else None,
            "second_half": round(b.pnl.mean(), 4) if len(b) else None}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=float, default=30)
    a = ap.parse_args(argv)
    for series in ("4h", "1h"):
        ms = markets(series, a.days)
        print(f"\n=== BTC Up/Down {series}: {len(ms)} past markets (cached in {CACHE / series})")
        rows = []
        for entry in (0.40, 0.35, 0.30):
            for target in (0.50, 0.60, 0.70, 0.80):
                rows.append({"rule": f"buy <= {entry:.2f}, sell at {target:.2f}"}
                            | summarize(simulate(ms, threshold, entry=entry, target=target)))
            rows.append({"rule": f"buy <= {entry:.2f}, hold to result"}
                        | summarize(simulate(ms, threshold, entry=entry, target=1.01)))
        for z in (-2.0, -2.5, -3.0):
            rows.append({"rule": f"z-score <= {z:g}, sell at mean"} | summarize(simulate(ms, zscore, z_entry=z)))
        print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
