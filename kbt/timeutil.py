"""Exchange-time helpers and local-clock offset estimation.

Canonical event time is exchange time: sending_ts_ms (book), ts_ms (ticker,
trades), source_ts_ms (BRTI value time, stored as ts_ms) and received_at
(BRTI arrival at Kalshi). recv_ts_ms is the local PC clock and is used only
to measure latency, after correcting it with the offset estimated here.

offset_ms = per-minute median of (received_at - recv_ts_ms) on BRTI 1 Hz rows,
so  recv_ts_ms + offset_ms  is local receive time on Kalshi's clock. Because
received_at itself precedes our receipt by the Kalshi->us delivery time, this
offset absorbs that delivery time: latencies measured with it are relative to
the BRTI delivery path (BRTI latency has median ~0 by construction). A second
estimate, env_ms = per-minute max of (sending_ts_ms - recv_ts_ms) on book
messages, assumes the fastest book message each minute had ~0 latency; latency
under it is "excess over the best case of that minute". The true one-way
latency is at least the env-based number.

    python -m kbt.timeutil --all     # clock_offset.parquet per day + reports/phase1/latency.md
"""
import argparse
import json
import sys

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from kbt.config import load_config

MINUTE_MS = 60_000
HIST_LO, HIST_HI = -10_000, 300_000  # latency histogram range (ms), 1 ms bins


def minute_of(ts_ms):
    return (np.asarray(ts_ms, dtype="int64") // MINUTE_MS) * MINUTE_MS


def estimate_clock_offset(brti_1hz: pd.DataFrame, window_s: int = 60) -> pd.DataFrame:
    """Per-minute offset_ms: trailing `window_s` rolling median of received_at - recv_ts_ms,
    sampled at the last row of each minute (keyed by the minute of received_at)."""
    df = brti_1hz[["received_at", "recv_ts_ms"]].dropna().sort_values("received_at")
    if df.empty:
        return pd.DataFrame(columns=["minute_ms", "offset_ms", "n"])
    d = (df["received_at"] - df["recv_ts_ms"]).astype("float64")
    t = pd.to_datetime(df["received_at"].to_numpy(), unit="ms")
    med = pd.Series(d.to_numpy(), index=t).rolling(f"{int(window_s)}s").median()
    out = pd.DataFrame({"minute_ms": minute_of(df["received_at"]), "offset_ms": med.to_numpy()})
    g = out.groupby("minute_ms")
    res = pd.DataFrame({"offset_ms": g["offset_ms"].last(), "n": g.size()}).reset_index()
    return res


def add_book_envelope(offset: pd.DataFrame, minute_ms, sending_minus_recv) -> pd.DataFrame:
    """Attach env_ms = per-minute max of (sending_ts_ms - recv_ts_ms)."""
    s = pd.Series(np.asarray(sending_minus_recv, dtype="float64")).groupby(np.asarray(minute_ms)).max()
    env = s.rename("env_ms").rename_axis("minute_ms").reset_index()
    return offset.merge(env, on="minute_ms", how="outer").sort_values("minute_ms").reset_index(drop=True)


def offset_at(recv_ts_ms, offset: pd.DataFrame, col="offset_ms", max_gap_min=10):
    """Offset for each local receive time: the minute's value, else the nearest earlier
    minute within `max_gap_min`, else NaN. Lookup uses the local minute (the offset is
    < 1 min in practice, so the minute key is unambiguous enough for latency stats)."""
    o = offset[["minute_ms", col]].dropna().sort_values("minute_ms")
    q = pd.DataFrame({"minute_ms": minute_of(recv_ts_ms)})
    q["_i"] = np.arange(len(q))
    m = pd.merge_asof(q.sort_values("minute_ms"), o, on="minute_ms", direction="backward",
                      tolerance=max_gap_min * MINUTE_MS)
    return m.sort_values("_i")[col].to_numpy()


def latency_ms(recv_ts_ms, exch_ts_ms, offset: pd.DataFrame, col="offset_ms"):
    """One-way feed latency: recv_ts_ms + offset - exchange timestamp."""
    return np.asarray(recv_ts_ms, dtype="float64") + offset_at(recv_ts_ms, offset, col) - np.asarray(exch_ts_ms)


class LatencyHist:
    """Streaming 1-ms histogram so 50M+ book rows never need to sit in memory."""

    def __init__(self):
        self.counts = np.zeros(HIST_HI - HIST_LO + 1, dtype="int64")
        self.n_nan = 0

    def add(self, lat):
        lat = np.asarray(lat, dtype="float64")
        ok = np.isfinite(lat)
        self.n_nan += int((~ok).sum())
        idx = np.clip(np.round(lat[ok]).astype("int64"), HIST_LO, HIST_HI) - HIST_LO
        self.counts += np.bincount(idx, minlength=len(self.counts))

    def merge(self, other):
        self.counts += other.counts
        self.n_nan += other.n_nan

    @property
    def n(self):
        return int(self.counts.sum())

    def quantile(self, q):
        if self.n == 0:
            return float("nan")
        c = np.cumsum(self.counts)
        return float(np.searchsorted(c, q * c[-1]) + HIST_LO)

    def summary(self):
        qs = {f"p{int(q * 100)}": self.quantile(q) for q in (0.01, 0.5, 0.9, 0.99)}
        qs["p99.9"] = self.quantile(0.999)
        nz = np.nonzero(self.counts)[0]
        qs["min"] = float(nz[0] + HIST_LO) if len(nz) else float("nan")
        qs["max"] = float(nz[-1] + HIST_LO) if len(nz) else float("nan")
        qs["n"] = self.n
        return qs


# ---------------------------------------------------------------- per-day driver

def build_clock_day(day, cfg=None):
    """Write clock_offset.parquet for a converted day; return {feed: {col: LatencyHist}}."""
    from kbt.io.load import day_dir, load_day

    cfg = cfg or load_config()
    d = day_dir(day, cfg)
    b1 = load_day(day, "brti_1hz", cfg=cfg)
    off = estimate_clock_offset(b1, cfg.clock.offset_window_s)

    # book envelope, streamed by row group
    pf = pq.ParquetFile(d / "book_deltas.parquet")
    mins, envs = [], []
    for batch in pf.iter_batches(columns=["recv_ts_ms", "sending_ts_ms"], batch_size=2_000_000):
        r = batch.column("recv_ts_ms").to_numpy()
        s = batch.column("sending_ts_ms").to_numpy()
        e = pd.Series(s - r).groupby(minute_of(r)).max()
        mins.append(e.index.to_numpy())
        envs.append(e.to_numpy())
    if mins:
        env = pd.Series(np.concatenate(envs)).groupby(np.concatenate(mins)).max()
        off = add_book_envelope(off, env.index.to_numpy(), env.to_numpy())
    else:
        off["env_ms"] = np.nan
    off.to_parquet(d / "clock_offset.parquet", index=False)

    hists = {}
    for col in ("offset_ms", "env_ms"):
        h = {"book": LatencyHist(), "book_event": LatencyHist(), "trades": LatencyHist(), "ticker": LatencyHist(),
             "brti_5hz": LatencyHist()}
        for batch in pf.iter_batches(columns=["recv_ts_ms", "sending_ts_ms", "ts_ms"], batch_size=2_000_000):
            r = batch.column("recv_ts_ms").to_numpy()
            h["book"].add(latency_ms(r, batch.column("sending_ts_ms").to_numpy(), off, col))
            h["book_event"].add(latency_ms(r, batch.column("ts_ms").to_numpy(), off, col))
        for name, tcol in (("trades", "ts_ms"), ("ticker", "ts_ms"), ("brti_5hz", "received_at")):
            df = load_day(day, name, columns=["recv_ts_ms", tcol], cfg=cfg).dropna()
            h[name].add(latency_ms(df["recv_ts_ms"].to_numpy(), df[tcol].to_numpy(), off, col))
        hists[col] = h
    return off, hists


def write_latency_report(results, cfg=None):
    """results: {day: (offset_df, hists)} -> reports/phase1/latency.md + latency.png"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    cfg = cfg or load_config()
    out = cfg.paths.reports_dir / "phase1"
    out.mkdir(parents=True, exist_ok=True)

    tot = {col: {} for col in ("offset_ms", "env_ms")}
    for _, (_, hists) in results.items():
        for col, h in hists.items():
            for feed, hist in h.items():
                tot[col].setdefault(feed, LatencyHist()).merge(hist)
    offs = pd.concat([o.assign(day=day) for day, (o, _) in results.items()], ignore_index=True)

    lines = ["# Phase 1.2: clock offset and feed latency", "",
             f"Days: {', '.join(results)}", "",
             "## Local clock offset (Kalshi time − PC time)", "",
             "`offset_ms` = per-minute rolling median of `received_at − recv_ts_ms` on BRTI 1 Hz rows "
             f"({cfg.clock.offset_window_s} s window). Positive = PC clock behind Kalshi.", "",
             "| day | minutes | median offset ms | p5 | p95 | min | max | median env_ms |",
             "|---|---|---|---|---|---|---|---|"]
    for day, g in offs.groupby("day"):
        o = g["offset_ms"].dropna()
        lines.append(f"| {day} | {len(o)} | {o.median():.0f} | {o.quantile(.05):.0f} | {o.quantile(.95):.0f} | "
                     f"{o.min():.0f} | {o.max():.0f} | {g['env_ms'].median():.0f} |")
    lines += ["", "## One-way feed latency (ms)", "",
              "Latency = `recv_ts_ms + offset − exchange_ts`, exchange_ts = `sending_ts_ms` (book), `ts_ms` "
              "(book_event: the delta's matching-engine time, which is the book clock in book_top; trades; "
              "ticker), `received_at` (BRTI 5 Hz).", "",
              "- **vs BRTI path** (`offset_ms`): relative to BRTI delivery, which is ≈0 by construction.",
              "- **vs best case** (`env_ms`): excess over the fastest book message of the same minute. "
              "Lower bound on true latency, which also includes the unknown minimum network delay.", ""]
    for col, title in (("offset_ms", "vs BRTI path"), ("env_ms", "vs best case")):
        lines += [f"### {title}", "", "| feed | n | p1 | p50 | p90 | p99 | p99.9 | max |", "|---|---|---|---|---|---|---|---|"]
        for feed, h in tot[col].items():
            s = h.summary()
            lines.append(f"| {feed} | {s['n']:,} | {s['p1']:.0f} | {s['p50']:.0f} | {s['p90']:.0f} | {s['p99']:.0f} | "
                         f"{s['p99.9']:.0f} | {s['max']:.0f} |")
        lines.append("")
    lines += ["## Recommendation", "",
              "- Enable Windows time sync and resync before recording sessions: run `w32tm /resync` in an "
              "admin terminal (and check *Settings → Time & language → Date & time → Set time automatically*).",
              "- The backtest latency model (Phase 5) should sample book latency from the `env_ms` distribution "
              "plus `backtest.latency_ms` for compute and order round trip.", "",
              "![latency](latency.png)", ""]
    (out / "latency.md").write_text("\n".join(lines), encoding="utf-8")

    fig, axes = plt.subplots(1, 2, figsize=(12, 4))
    x = np.arange(HIST_LO, HIST_HI + 1)
    m = (x >= -100) & (x <= 1000)
    for feed, h in tot["env_ms"].items():
        c = h.counts[m]
        axes[0].plot(x[m], c / max(c.sum(), 1), label=feed)
    axes[0].set(title="Feed latency vs best case (env_ms)", xlabel="ms", ylabel="share per 1 ms", yscale="log")
    axes[0].legend()
    for day, g in offs.groupby("day"):
        axes[1].plot(pd.to_datetime(g["minute_ms"], unit="ms"), g["offset_ms"], ".", ms=2, label=day)
    axes[1].set(title="Clock offset (Kalshi − PC), per minute", ylabel="ms")
    axes[1].tick_params(axis="x", rotation=30)
    fig.tight_layout()
    fig.savefig(out / "latency.png", dpi=110)
    plt.close(fig)
    return out / "latency.md"


def main(argv=None):
    from kbt.io.load import days

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--date")
    g.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config()
    ds = days(cfg) if args.all else [args.date]
    results = {}
    for day in ds:
        results[day] = build_clock_day(day, cfg)
        print(f"[clock] {day}: book p50/p99 (env) = "
              f"{results[day][1]['env_ms']['book'].quantile(.5):.0f}/{results[day][1]['env_ms']['book'].quantile(.99):.0f} ms")
    print(write_latency_report(results, cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
