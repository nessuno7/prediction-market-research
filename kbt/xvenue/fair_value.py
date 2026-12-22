"""Fair-value backtest for Polymarket BTC Up/Down 1h and 4h markets. Reads only; places nothing.

    python -m kbt.xvenue.fair_value

"Up" wins if BTC closes at or above where it opened (Binance BTCUSDT; Binance prices reproduce 213 of 219 past
results). So at any moment its fair chance is roughly

    P(Up) = N( ln(S / S0) / (k * sigma * sqrt(minutes left)) )

S = BTC now, S0 = BTC at the market's open, sigma = BTC volatility per minute (from the past 60 min or 24 h),
k = a scale for fat tails. A trade buys Up when the fair price is above Polymarket's by more than a threshold,
Down when below, and holds to the result.

No peeking: the model only uses BTC candles that closed at least one minute before Polymarket's price point,
and the trade fills at Polymarket's NEXT price point plus 1 cent, with the 1% fee. Variants (sigma window, k,
threshold) are chosen on the first half of the markets and tested once on the second half.

Part 1 checks whether the model knows something the market doesn't: across all minutes, is (result - market
price) positive when (fair - market price) is? And which of the two has the lower Brier score?
"""
import math
import time

import numpy as np
import pandas as pd

from kbt.xvenue.stream import unit_fee
from kbt.xvenue.vol_study import btc_minutes, load_markets

SLIP = 0.01
FEE = {"enabled": True, "rate": 0.01, "exponent": 1, "taker_only": True}
EDGE_BINS = [-1, -0.15, -0.08, -0.04, -0.01, 0.01, 0.04, 0.08, 0.15, 1]
EDGE_LABELS = ["<-15", "-15..-8", "-8..-4", "-4..-1", "-1..1", "1..4", "4..8", "8..15", ">15"]


def ncdf(x):
    return 0.5 * (1 + np.vectorize(math.erf)(x / math.sqrt(2)))


def minute_table(ms, btc, lag_min=1):
    lr = np.log(btc).diff()
    sig = {"60m": lr.rolling(60, min_periods=30).std(), "24h": lr.rolling(1440, min_periods=720).std()}
    rows = []
    for m in ms:
        s0 = btc.get(m["start"] - 60)                 # close of the candle before the open = the open
        if s0 is None:
            continue
        pts = pd.Series([p for _, p in m["prices"]], index=[t for t, _ in m["prices"]], dtype=float)
        pts = pts[~pts.index.duplicated(keep="last")]
        t = pts.index.values
        info = (t // 60) * 60 - 60 * (1 + lag_min)    # open time of the last candle we may use
        df = pd.DataFrame({"slug": m["slug"], "series": m["series"], "start": m["start"], "t": t, "p": pts.values,
                           "p_next": pts.shift(-1).values, "S": btc.reindex(info).values, "S0": s0,
                           "left_min": (m["end"] - (info + 60)) / 60, "up": float(m["up_won"])})
        for name, s in sig.items():
            df["sig_" + name] = s.reindex(info).values
        rows.append(df)
    d = pd.concat(rows, ignore_index=True)
    return d[d.S.notna() & d.p_next.notna() & (d.left_min >= 2)].reset_index(drop=True)


def fair(d, window, k):
    z = np.log(d.S / d.S0) / (k * d["sig_" + window] * np.sqrt(d.left_min))
    return pd.Series(ncdf(z.to_numpy()), index=d.index).clip(0.001, 0.999)


def fee(px):
    return unit_fee("polymarket", min(0.99, max(0.01, px)), FEE) or 0.0


def trades(d, window, k, thr):
    """First minute per market where |fair - market| > thr; buy the cheap side at the next price, hold."""
    d = d.assign(f=fair(d, window, k))
    d = d[(d.f - d.p).abs() > thr]
    out = []
    for slug, g in d.groupby("slug", sort=False):
        r = g.iloc[0]
        buy_up = r.f > r.p
        px = min(0.99, (r.p_next if buy_up else 1 - r.p_next) + SLIP)
        won = r.up == 1.0 if buy_up else r.up == 0.0
        out.append({"slug": slug, "start": r.start, "series": r.series, "edge_seen": abs(r.f - r.p),
                    "price": px, "pnl": (1.0 if won else 0.0) - px - fee(px), "won": won})
    return pd.DataFrame(out)


def stats(tr):
    if tr.empty:
        return {"trades": 0}
    se = tr.pnl.std(ddof=1) / math.sqrt(len(tr)) if len(tr) > 1 else float("nan")
    return {"trades": len(tr), "win_rate": f"{tr.won.mean():.0%}", "avg_price": round(tr.price.mean(), 2),
            "avg_pnl_c": round(100 * tr.pnl.mean(), 2), "t_stat": round(tr.pnl.mean() / se, 2) if se == se and se else None,
            "total_per_share": round(tr.pnl.sum(), 2)}


def part1(d, window, k):
    d = d.assign(f=fair(d, window, k)).dropna(subset=["f"])
    d["eb"] = pd.cut(d.f - d.p, EDGE_BINS, labels=EDGE_LABELS)
    rows = []
    for eb, g in d.groupby("eb", observed=True):
        per = g.groupby("slug").apply(lambda x: (x.up - x.p).mean(), include_groups=False)
        rows.append({"fair_minus_market_c": eb, "minutes": len(g), "markets": len(per),
                     "result_minus_market_c": round(100 * (g.up - g.p).mean(), 1),
                     "t_by_market": round(per.mean() / (per.std(ddof=1) / math.sqrt(len(per))), 1) if len(per) > 2 else None})
    brier = {"market": ((d.p - d.up) ** 2).mean(), "model": ((d.f - d.up) ** 2).mean(),
             "average of both": (((d.p + d.f) / 2 - d.up) ** 2).mean()}
    return pd.DataFrame(rows), brier


def main():
    ms = load_markets()
    btc = btc_minutes(min(m["start"] for m in ms) - 2 * 86400, max(m["end"] for m in ms))
    starts = np.sort(np.unique([m["start"] for m in ms]))
    cut = starts[len(starts) // 2]
    for lag in (1, 0):
        d = minute_table(ms, btc, lag_min=lag)
        train, test = d[d.start < cut], d[d.start >= cut]
        print(f"\n######## model uses the BTC candle closing "
              f"{'1 min before the Polymarket point (conservative)' if lag else 'at the Polymarket point (fresh BTC)'}"
              f"; {d.slug.nunique()} markets, {len(d)} minutes")
        grid = []
        for w in ("60m", "24h"):
            for k in (0.8, 1.0, 1.25, 1.5, 2.0):
                b = ((fair(train, w, k) - train.up) ** 2).mean()
                for thr in (0.03, 0.05, 0.08, 0.12, 0.20):
                    tr = trades(train, w, k, thr)
                    grid.append({"window": w, "k": k, "thr": thr, "brier": b,
                                 "n": len(tr), "avg": tr.pnl.mean() if len(tr) else np.nan})
        g = pd.DataFrame(grid)
        best_cal = g.sort_values("brier").iloc[0]
        print(f"best-calibrated model on the first half: sigma over {best_cal.window}, k = {best_cal.k:g}")
        tab, brier = part1(test, best_cal.window, best_cal.k)
        print("Part 1 (second half): does the gap between model and market predict the result?")
        print(tab.to_string(index=False))
        print("Brier score, lower is better: " + ", ".join(f"{n} {v:.4f}" for n, v in brier.items()))
        pick = g[g.n >= 15].sort_values("avg", ascending=False).iloc[0]
        print(f"\nPart 2: best rule on the first half: sigma {pick.window}, k {pick.k:g}, trade when gap > "
              f"{100 * pick.thr:.0f}c ({int(pick.n)} trades, {100 * pick.avg:+.2f}c each)")
        print("  tested once on the second half:", stats(trades(test, pick.window, pick.k, pick.thr)))
        print("  same rule, best-calibrated model:",
              stats(trades(test, best_cal.window, best_cal.k, pick.thr)))
        print("  by series (second half):")
        tr = trades(test, pick.window, pick.k, pick.thr)
        for s, x in tr.groupby("series"):
            print("   ", s, stats(x))
    print(f"\nfirst half = markets before {time.strftime('%m-%d %H:%M', time.gmtime(cut))} UTC")


if __name__ == "__main__":
    main()
