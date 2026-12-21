"""Dips and peaks by BTC volatility regime, on past Polymarket BTC Up/Down markets. Reads only.

    python -m kbt.xvenue.vol_study

Uses the 1-minute price histories cached by dip_study (data/xvenue/dips/) and Binance 1-minute BTC candles
(cached to data/xvenue/dips/btc_1m.csv.gz). For every minute of every market:
  z       = (Up price - its rolling mean) / rolling std, window a quarter of the market (15 min on 1h, 60 on 4h)
  regime  = BTC volatility before that minute (std of 1-minute log returns over the past 24 h, and over the
            past 60 min), split into low / mid / high thirds
  move    = how the Up price changes over the next quarter of the market

Part 1 (what happens after a dip or peak) averages the move for each regime and z bucket. A positive move
after a negative z means dips bounce; a negative one means they keep falling. Standard errors are clustered
by market, because the minutes of one market are not independent.

Part 2 (a trade rule per regime) picks, on the first half of the markets only, the z level and the direction
(buy the dip, or follow the move) that did best in each regime, then tests those exact choices once on the
second half. Costs: 1 cent of slippage each way plus the 1% fee. One trade per market and side.
"""
import glob
import json
import math
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from kbt.xvenue.stream import unit_fee

DIPS = Path(__file__).resolve().parents[2] / "data" / "xvenue" / "dips"
KLINES = "https://data-api.binance.vision/api/v3/klines"
SLIP = 0.01
FEE = {"enabled": True, "rate": 0.01, "exponent": 1, "taker_only": True}
Z_BUCKETS = [-np.inf, -3, -2, -1, 1, 2, 3, np.inf]
Z_LABELS = ["<-3", "-3..-2", "-2..-1", "-1..1", "1..2", "2..3", ">3"]


# ---------- data ----------

def load_markets():
    out = []
    for series in ("1h", "4h"):
        for f in sorted(glob.glob(str(DIPS / series / "*.json"))):
            d = json.loads(Path(f).read_text())
            if d and len(d.get("prices", [])) >= 20:
                d["series"] = series
                out.append(d)
    return out


def btc_minutes(start_s, end_s):
    """Binance BTCUSDT 1-minute closes, indexed by minute (unix s), cached and extended as needed."""
    f = DIPS / "btc_1m.csv.gz"
    have = pd.read_csv(f) if f.exists() else pd.DataFrame(columns=["t", "close"])
    need = []
    if have.empty:
        need = [(start_s, end_s)]
    else:
        if start_s < have.t.min():
            need.append((start_s, int(have.t.min()) - 60))
        if end_s > have.t.max():
            need.append((int(have.t.max()) + 60, end_s))
    rows = []
    for a, b in need:
        t = a
        while t <= b:
            r = requests.get(KLINES, params={"symbol": "BTCUSDT", "interval": "1m", "startTime": t * 1000,
                                             "endTime": b * 1000, "limit": 1000}, timeout=20)
            r.raise_for_status()
            k = r.json()
            if not k:
                break
            rows += [(int(x[0]) // 1000, float(x[4])) for x in k]
            t = int(k[-1][0]) // 1000 + 60
            time.sleep(0.1)
    if rows:
        have = pd.concat([have, pd.DataFrame(rows, columns=["t", "close"])]).drop_duplicates("t").sort_values("t")
        f.parent.mkdir(parents=True, exist_ok=True)
        have.to_csv(f, index=False)
    s = have.set_index("t")["close"].astype(float)
    return s[(s.index >= start_s) & (s.index <= end_s)]


def minute_table(ms, btc):
    """One row per market minute: z, forward move, outcome, volatility before that minute."""
    lr = np.log(btc).diff()
    vol_24h = lr.rolling(1440, min_periods=720).std()
    vol_60m = lr.rolling(60, min_periods=30).std()
    rows = []
    for m in ms:
        p = pd.Series([x for _, x in m["prices"]], index=[t for t, _ in m["prices"]], dtype=float)
        p = p[~p.index.duplicated(keep="last")]
        n = len(p)
        w = max(5, n // 4)
        mu, sd = p.rolling(w).mean(), p.rolling(w).std()
        z = (p - mu) / sd
        fwd = p.shift(-w) - p
        minute = (p.index // 60) * 60 - 60                   # the last full candle before this minute
        up = 1.0 if m["up_won"] else 0.0
        df = pd.DataFrame({"slug": m["slug"], "series": m["series"], "start": m["start"], "t": p.index,
                           "i": np.arange(n), "n": n, "p": p.values, "z": z.values, "sd": sd.values,
                           "fwd": fwd.values, "to_end": up - p.values,
                           "vol_24h": vol_24h.reindex(minute).values, "vol_60m": vol_60m.reindex(minute).values,
                           "up_won": m["up_won"]})
        rows.append(df)
    t = pd.concat(rows, ignore_index=True)
    # keep minutes where z means something: a real spread, price not pinned near 0 or 1, a quarter left
    return t[(t.sd > 0.01) & t.p.between(0.05, 0.95) & t.z.notna() & t.vol_24h.notna() & (t.i < t.n * 0.75)]


# ---------- part 1: after a dip or peak ----------

def clustered(g, col):
    """Mean of col with a standard error clustered by market."""
    per = g.groupby("slug")[col].agg(["sum", "size"])
    k = len(per)
    mean = per["sum"].sum() / per["size"].sum()
    if k < 3:
        return mean, float("nan"), k
    resid = g[col] - mean
    s = resid.groupby(g.slug).sum()
    se = math.sqrt((s ** 2).sum()) / per["size"].sum() * math.sqrt(k / (k - 1))
    return mean, se, k


def after_extremes(t, regime_col):
    t = t.copy()
    t["zb"] = pd.cut(t.z, Z_BUCKETS, labels=Z_LABELS)
    out = []
    for (reg, zb), g in t.groupby([regime_col, "zb"], observed=True):
        mean, se, k = clustered(g.dropna(subset=["fwd"]), "fwd")
        out.append({"regime": reg, "z": zb, "markets": k, "minutes": len(g),
                    "next_move_c": round(100 * mean, 2), "t_stat": round(mean / se, 1) if se == se and se else None})
    return pd.DataFrame(out).pivot(index="z", columns="regime", values=["next_move_c", "t_stat", "markets"])


# ---------- part 2: a rule per regime ----------

def cost(px):
    px = min(0.99, max(0.01, px))
    return unit_fee("polymarket", px, FEE) or 0.0


def trades(t, k, direction):
    """First trigger per market and side. direction 'revert' buys the dipped side (Up when z <= -k, Down when
    z >= k); 'follow' buys the side that is moving. Hold a quarter of the market (or to the end)."""
    out = []
    for slug, g in t.groupby("slug", sort=False):
        for sign in (-1, 1):                                   # -1: Up has dipped, +1: Up has peaked
            hit = g[(g.z * sign) >= k]
            if hit.empty:
                continue
            r = hit.iloc[0]
            buy_up = (sign == -1) == (direction == "revert")
            entry = r.p if buy_up else 1 - r.p
            if pd.notna(r.fwd):
                exit_ = (r.p + r.fwd) if buy_up else 1 - (r.p + r.fwd)
                buy, sell = min(0.99, entry + SLIP), max(0.01, exit_ - SLIP)
                pnl = sell - buy - cost(buy) - cost(sell)
            else:
                won = r.up_won if buy_up else not r.up_won
                buy = min(0.99, entry + SLIP)
                pnl = (1.0 if won else 0.0) - buy - cost(buy)
            out.append({"slug": slug, "regime": r.regime, "pnl": pnl, "buy": buy})
    return pd.DataFrame(out)


def pick_and_test(t):
    starts = np.sort(t.start.unique())
    cut = starts[len(starts) // 2]
    train, test = t[t.start < cut], t[t.start >= cut]
    rows = []
    for reg in ("low", "mid", "high"):
        best = None
        for k in (1.0, 1.5, 2.0, 2.5, 3.0):
            for d in ("revert", "follow"):
                tr = trades(train[train.regime == reg], k, d)
                if len(tr) < 10:
                    continue
                avg = tr.pnl.mean()
                if best is None or avg > best[0]:
                    best = (avg, k, d, len(tr))
        if best is None:
            continue
        avg, k, d, n = best
        te = trades(test[test.regime == reg], k, d)
        se = te.pnl.std(ddof=1) / math.sqrt(len(te)) if len(te) > 1 else float("nan")
        rows.append({"regime": reg, "chosen_rule": f"{d} at |z| >= {k:g}", "train_trades": n,
                     "train_avg_c": round(100 * avg, 2), "test_trades": len(te),
                     "test_avg_c": round(100 * te.pnl.mean(), 2) if len(te) else None,
                     "test_t": round(te.pnl.mean() / se, 2) if se == se and se else None,
                     "test_total_$_per_share": round(te.pnl.sum(), 2) if len(te) else None})
    return pd.DataFrame(rows), cut


def main():
    ms = load_markets()
    lo = min(m["start"] for m in ms) - 2 * 86400
    hi = max(m["end"] for m in ms)
    btc = btc_minutes(lo, hi)
    t = minute_table(ms, btc)
    n1h = sum(m["series"] == "1h" for m in ms)
    print(f"{len(ms)} markets ({n1h} 1h, {len(ms) - n1h} 4h), {len(t)} usable minutes, "
          f"{len(btc)} BTC candles from {time.strftime('%m-%d', time.gmtime(btc.index.min()))}")
    starts = np.sort(t.start.unique())
    train_mask = t.start < starts[len(starts) // 2]
    for col, name in (("vol_24h", "BTC volatility over the past 24 h"), ("vol_60m", "BTC volatility over the past 60 min")):
        q = t.loc[train_mask, col].quantile([1 / 3, 2 / 3]).values      # thresholds from the first half only
        t["regime"] = pd.cut(t[col], [-np.inf, q[0], q[1], np.inf], labels=["low", "mid", "high"])
        print(f"\n===== regime = {name} (thirds at {q[0] * 1e4:.1f} and {q[1] * 1e4:.1f} bp per minute)")
        print("Part 1: move of the Up price over the next quarter of the market, in cents, by z of the Up price")
        print(after_extremes(t, "regime").to_string())
        res, cut = pick_and_test(t)
        print(f"\nPart 2: best rule per regime chosen on markets before "
              f"{time.strftime('%m-%d %H:%M', time.gmtime(cut))} UTC, tested once on the rest")
        print(res.to_string(index=False))


if __name__ == "__main__":
    main()
