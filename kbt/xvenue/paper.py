"""Paper trading report for the stream recorder's paper.csv.gz (BTC 5m/15m, Polymarket vs Limitless).

    python -m kbt.xvenue.paper                 # everything recorded so far
    python -m kbt.xvenue.paper --since 2026-12-09T05:00

Two views of the same episodes (an episode = a gap from the moment it opens until it closes; profit is after
taker fees on both legs, walked through the stored depth):

  by duration   profit at the moment the gap opened, bucketed by how long it stayed open
                (<0.5 s, >=0.5 s, >=1 s, >=2 s), as in the earlier analysis
  by delay      a bot that needs d seconds to get both orders in: it trades only if the gap is still open
                d seconds later, at the prices and size in force then, once per episode. Capital is the
                cost of both legs, locked until the market closes and pays out.

Episodes cut short by a sleep/freeze of the machine or by the recorder stopping are left out, and so are
episodes that open in the 2 minutes after a gap in the recording (feeds still reconnecting).
"""
import argparse
import glob
from pathlib import Path

import pandas as pd

from kbt.config import load_config

BUCKETS = (("<0.5s", lambda d: d < 0.5), (">=0.5s", lambda d: d >= 0.5), (">=1s", lambda d: d >= 1),
           (">=2s", lambda d: d >= 2))
SETTLE_GRACE_MS = 120_000


def load(root, since_ms=None):
    def read(name):
        fs = sorted(glob.glob(str(Path(root) / "*" / f"{name}.csv.gz")))
        return pd.concat([pd.read_csv(f) for f in fs], ignore_index=True) if fs else pd.DataFrame()

    p, e = read("paper"), read("events")
    if p.empty:
        return p, 0.0, 0
    beats = e[(e.venue == "system") & (e.event == "heartbeat")].recv_ms if not e.empty else pd.Series(dtype=float)
    gaps = e[(e.venue == "system") & (e.event == "gap")].recv_ms if not e.empty else pd.Series(dtype=float)
    if since_ms:
        p, beats = p[p.open_ms >= since_ms], beats[beats >= since_ms]
    hours = len(beats) / 60.0                      # one heartbeat per minute while the recorder is awake
    n_cut = int(p.close_ms.isna().sum())
    p = p[p.close_ms.notna()]
    for g in gaps:
        p = p[~p.open_ms.between(g - 1, g + SETTLE_GRACE_MS)]
    return p.reset_index(drop=True), hours, n_cut


def peak_capital(fills):
    """Most money tied up at once: each trade's cost is locked from its fill until its market closes."""
    if fills.empty:
        return 0.0
    ev = pd.concat([pd.DataFrame({"t": fills.fill_ms, "x": fills.cost}),
                    pd.DataFrame({"t": fills.market_close_ms, "x": -fills.cost})]).sort_values("t", kind="stable")
    return float(ev.x.cumsum().max())


def report(p, hours, n_cut, delays):
    out = []
    w = out.append
    span = (f"{pd.to_datetime(p.open_ms.min(), unit='ms'):%Y-%m-%d %H:%M} -> "
            f"{pd.to_datetime(p.open_ms.max(), unit='ms'):%Y-%m-%d %H:%M} UTC") if len(p) else "-"
    w(f"Paper trading, BTC 5m/15m, Polymarket vs Limitless. Episodes {len(p)} ({span}); "
      f"recorder awake {hours:.2f} h; {n_cut} cut short by a stop or sleep, left out.")
    per_h = (lambda x: x / hours) if hours else (lambda x: float("nan"))

    w("\nBy how long the gap lasted (profit at the moment it opened):")
    w(f"  {'bucket':8} {'episodes':>8} {'profit':>10} {'per hour':>9} {'per 24h':>9}")
    for name, f in BUCKETS:
        s = p[p.duration_s.map(f)]
        w(f"  {name:8} {len(s):8d} {s.open_profit.sum():10.2f} {per_h(s.open_profit.sum()):9.2f} "
          f"{per_h(s.open_profit.sum()) * 24:9.2f}")

    w("\n  per series:")
    w(f"  {'series':16} " + " ".join(f"{n:>16}" for n, _ in BUCKETS))
    for series, g in p.groupby("series"):
        cells = []
        for _, f in BUCKETS:
            s = g[g.duration_s.map(f)]
            cells.append(f"{len(s):4d}  ${s.open_profit.sum():9.2f}")
        w(f"  {series:16} " + " ".join(f"{c:>16}" for c in cells))

    w("\nBy reaction delay (a bot that gets both orders in d seconds after the gap opens):")
    w(f"  {'delay':6} {'trades':>6} {'missed':>6} {'profit':>9} {'per hour':>9} {'capital used':>12} "
      f"{'peak locked':>11} {'median trade $':>14}")
    for d in delays:
        c = f"d{d:g}"
        if f"{c}_filled" not in p:
            continue
        filled = p[p[f"{c}_filled"].astype(str).str.lower() == "true"]
        fills = pd.DataFrame({"fill_ms": filled.open_ms + d * 1000, "market_close_ms": filled.market_close_ms,
                              "cost": filled[f"{c}_cost"]})
        prof = filled[f"{c}_profit"].sum()
        w(f"  {d:5g}s {len(filled):6d} {len(p) - len(filled):6d} {prof:9.2f} {per_h(prof):9.2f} "
          f"{fills.cost.sum():12.2f} {peak_capital(fills):11.2f} {fills.cost.median() if len(fills) else 0:14.2f}")

    w("\nBy hour (UTC): episodes / profit at open of gaps lasting >=1s / 1 s bot's profit")
    p = p.assign(hour=pd.to_datetime(p.open_ms, unit="ms").dt.floor("h"))
    for h, g in p.groupby("hour"):
        g1 = g[g.duration_s >= 1]
        d1 = g[g.get("d1_filled", pd.Series(False, index=g.index)).astype(str).str.lower() == "true"]
        w(f"  {h:%m-%d %H:00}  {len(g):4d}  ${g1.open_profit.sum():8.2f}  ${d1.get('d1_profit', pd.Series(dtype=float)).sum():8.2f}")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=Path("data/xvenue/stream"))
    ap.add_argument("--since", help="only episodes from this UTC time on, e.g. 2026-12-09T05:00")
    a = ap.parse_args(argv)
    since = int(pd.Timestamp(a.since).value // 10**6) if a.since else None
    delays = load_config().xvenue.stream.paper_delays_s
    p, hours, n_cut = load(a.root, since)
    if p.empty:
        print("no paper trades recorded yet")
        return
    print(report(p, hours, n_cut, delays))


if __name__ == "__main__":
    main()
