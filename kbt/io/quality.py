"""Data-quality report per recorded day, and the usable-market list.

    python -m kbt.io.quality --all      # reports/phase1/quality_<date>.md + .png, market_quality.parquet

Per market (life = (open, close], 100 ms grid in exchange time):
  cov_book   share of grid points whose reconstructed book is valid (book_top)
  cov_brti   share with fresh BRTI: last 5 Hz tick <= book_stale_ms old and delivered on time
  coverage   share with both; usable = coverage >= data.usable_min_coverage

"Delivered on time": after a PC or recorder stall, Kalshi's backlog arrives with normal
exchange timestamps, so gaps in exchange time miss it. A BRTI row is late when its
recv - received_at exceeds the trailing 30-min median of that quantity by more than
book_stale_ms; the book shares the connection, so late BRTI also means a stale book.
"""
import argparse
import json
import sys

import numpy as np
import pandas as pd

from kbt.book.orderbook import ticker_close_ms
from kbt.config import load_config
from kbt.io.hist_fetch import round_half_up_cents, settle_values
from kbt.io.load import day_dir, days, load_day

GRID_MS = 100
MARKET_MS = 900_000


def _intervals(ts, flag, step_ms):
    """Runs of True in `flag` over sorted grid `ts` -> DataFrame[start_ms, end_ms, seconds]."""
    flag = np.asarray(flag, dtype=bool)
    if not flag.any():
        return pd.DataFrame(columns=["start_ms", "end_ms", "seconds"])
    d = np.diff(np.r_[0, flag.astype(np.int8), 0])
    starts, ends = np.nonzero(d == 1)[0], np.nonzero(d == -1)[0] - 1
    out = pd.DataFrame({"start_ms": ts[starts], "end_ms": ts[ends] + step_ms})
    out["seconds"] = (out["end_ms"] - out["start_ms"]) / 1000
    return out


def brti_lateness(b5: pd.DataFrame, stale_ms: int) -> np.ndarray:
    """True where a 5 Hz row reached us > stale_ms later than usual (backlog after a stall)."""
    d = (b5["recv_ts_ms"] - b5["received_at"]).astype("float64")
    base = pd.Series(d.to_numpy(), index=pd.to_datetime(b5["ts_ms"].to_numpy(), unit="ms")).rolling("30min").median()
    return (d.to_numpy() - base.to_numpy()) > stale_ms


def day_markets(day, cfg, span):
    """Markets whose life overlaps the recording span, with strike/settlement data."""
    hist_path = cfg.paths.hist_dir / "markets.parquet"
    frames = []
    if hist_path.exists():
        frames.append(pd.read_parquet(hist_path))
    loc = load_day(day, "markets", cfg=cfg)
    frames.append(loc)
    mk = pd.concat(frames, ignore_index=True).drop_duplicates("ticker", keep="first")
    mk = mk[["ticker", "open_ms", "close_ms", "floor_strike", "expiration_value", "result"]].copy()
    # tickers seen in the book but not (yet) settled in any markets file
    top = load_day(day, "book_top", columns=["ticker"], cfg=cfg)
    seen = set(top["ticker"].astype(str).unique())
    extra = sorted(seen - set(mk["ticker"]))
    if extra:
        close = [ticker_close_ms(t) for t in extra]
        mk = pd.concat([mk, pd.DataFrame({"ticker": extra, "close_ms": close,
                                          "open_ms": [c - MARKET_MS if c else None for c in close]})],
                       ignore_index=True)
    mk = mk.dropna(subset=["open_ms", "close_ms"])
    mk["open_ms"] = mk["open_ms"].astype("int64")
    mk["close_ms"] = mk["close_ms"].astype("int64")
    lo, hi = span
    mk = mk[(mk["close_ms"] > lo) & (mk["open_ms"] < hi)]
    return mk.sort_values("open_ms").reset_index(drop=True)


def strike_chain(mk_all: pd.DataFrame, tickers) -> pd.Series:
    """floor_strike[i] == expiration_value of the market closing at open[i] (to the cent)."""
    prev = mk_all.set_index("close_ms")["expiration_value"]
    m = mk_all[mk_all["ticker"].isin(tickers)].copy()
    m["prev_expiration"] = m["open_ms"].map(prev)
    ok = ((m["floor_strike"] - m["prev_expiration"]).abs() < 0.005).astype("float64")
    ok[m["prev_expiration"].isna() | m["floor_strike"].isna()] = np.nan
    return pd.Series(ok.to_numpy(), index=m["ticker"].to_numpy())


def market_quality(day, cfg=None):
    cfg = cfg or load_config()
    stale = cfg.data.book_stale_ms
    b5 = load_day(day, "brti_5hz", cfg=cfg).sort_values("ts_ms").reset_index(drop=True)
    b5["late"] = brti_lateness(b5, stale)
    b1 = load_day(day, "brti_1hz", cfg=cfg)
    top = load_day(day, "book_top", columns=["ts_ms", "ticker", "valid"], cfg=cfg)
    top["ticker"] = top["ticker"].astype(str)
    span = (int(b5["ts_ms"].min()), int(b5["ts_ms"].max()))
    mk = day_markets(day, cfg, span)

    # final streamed settle_avg per close
    fin = b1[(b1["settle_n"] == cfg.market.window_s)].dropna(subset=["settle_window_end_ms"])
    fin = fin.assign(close_ms=fin["settle_window_end_ms"].astype("int64")).drop_duplicates("close_ms", keep="last")
    settle_avg = fin.set_index("close_ms")["settle_avg"]

    off_mean, off_n = settle_values(b1[["ts_ms", "value"]], mk["close_ms"].to_numpy(dtype="int64"),
                                    cfg.market.window_s, cfg.market.settle_end_offset_s)
    official = dict(zip(mk["ticker"], np.where(off_n == cfg.market.window_s, round_half_up_cents(off_mean), np.nan)))

    hist_mk = (pd.read_parquet(cfg.paths.hist_dir / "markets.parquet")
               if (cfg.paths.hist_dir / "markets.parquet").exists() else mk)
    chain = strike_chain(pd.concat([hist_mk, mk]).drop_duplicates("ticker"), mk["ticker"])
    sc_path = cfg.paths.hist_dir / "settle_check.parquet"
    cf_mean = (pd.read_parquet(sc_path).set_index("ticker")["cf_mean"] if sc_path.exists() else pd.Series(dtype=float))

    rows, invalid = [], []
    bt = b5["ts_ms"].to_numpy()
    for m in mk.itertuples(index=False):
        grid = np.arange(m.open_ms + GRID_MS, m.close_ms + 1, GRID_MS, dtype=np.int64)
        i = np.searchsorted(bt, grid, side="right") - 1
        has = i >= 0
        age = np.where(has, grid - bt[np.maximum(i, 0)], np.inf)
        late = np.where(has, b5["late"].to_numpy()[np.maximum(i, 0)], True)
        brti_ok = (age <= stale) & ~late
        g = top[top["ticker"] == m.ticker]
        if len(g):
            j = np.searchsorted(g["ts_ms"].to_numpy(), grid, side="right") - 1
            book_ok = np.where(j >= 0, g["valid"].to_numpy()[np.maximum(j, 0)], False)
        else:
            book_ok = np.zeros(len(grid), dtype=bool)
        both = book_ok & brti_ok
        sa = settle_avg.get(m.close_ms, np.nan)
        rows.append({
            "day": day, "ticker": m.ticker, "open_ms": m.open_ms, "close_ms": m.close_ms,
            "cov_book": book_ok.mean(), "cov_brti": brti_ok.mean(), "coverage": both.mean(),
            "floor_strike": m.floor_strike, "expiration_value": m.expiration_value, "result": m.result,
            "strike_chain_ok": chain.get(m.ticker, np.nan),
            "settle_avg_final": sa, "settle_avg_diff": sa - m.expiration_value,
            "stream_official": official[m.ticker], "stream_official_diff": official[m.ticker] - m.expiration_value,
            "cf_mean": cf_mean.get(m.ticker, np.nan),
        })
        iv = _intervals(grid, ~book_ok, GRID_MS)
        if len(iv):
            invalid.append(iv.assign(ticker=m.ticker))
    q = pd.DataFrame(rows)
    q["usable"] = (q["coverage"] >= cfg.data.usable_min_coverage) & q["result"].notna()

    gaps = b5[["ts_ms"]].assign(gap_ms=b5["ts_ms"].diff()).query("gap_ms > @stale")
    gaps = pd.DataFrame({"start_ms": gaps["ts_ms"] - gaps["gap_ms"], "end_ms": gaps["ts_ms"],
                         "seconds": gaps["gap_ms"] / 1000})
    late_iv = _intervals(bt, b5["late"].to_numpy(), 200)
    invalid = pd.concat(invalid, ignore_index=True) if invalid else pd.DataFrame(
        columns=["start_ms", "end_ms", "seconds", "ticker"])
    return q, {"brti_gaps": gaps, "late": late_iv, "book_invalid": invalid, "span": span, "b5": b5}


def _fmt_ts(ms):
    return pd.to_datetime(ms, unit="ms").strftime("%H:%M:%S")


def write_day_report(day, q, extra, cfg):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out = cfg.paths.reports_dir / "phase1"
    out.mkdir(parents=True, exist_ok=True)
    d = day_dir(day, cfg)
    stats = json.loads((d / "book_stats.json").read_text()) if (d / "book_stats.json").exists() else {}
    off = pd.read_parquet(d / "clock_offset.parquet") if (d / "clock_offset.parquet").exists() else None
    man = json.loads((d / "_manifest.json").read_text())
    lo, hi = extra["span"]
    sd = q["settle_avg_diff"].dropna()
    so = q["stream_official_diff"].dropna()
    ch = q["strike_chain_ok"].dropna()

    L = [f"# Data quality {day}", "",
         f"Recording span (BRTI exchange time): {_fmt_ts(lo)} → {_fmt_ts(hi)} UTC ({(hi - lo) / 3.6e6:.1f} h)", "",
         "## Summary", "", "| metric | value |", "|---|---|",
         f"| markets overlapping the recording | {len(q)} |",
         f"| usable markets (coverage ≥ {cfg.data.usable_min_coverage:.0%}, settled) | {int(q['usable'].sum())} |",
         f"| median coverage | {q['coverage'].median():.4f} |",
         f"| rows: book deltas / trades / ticker / BRTI 5 Hz | {man['rows'].get('book_deltas', 0):,} / "
         f"{man['rows'].get('trades', 0):,} / {man['rows'].get('ticker', 0):,} / {man['rows'].get('brti_5hz', 0):,} |",
         f"| BRTI 5 Hz gaps > {cfg.data.book_stale_ms / 1000:.0f} s (exchange time) | {len(extra['brti_gaps'])}, "
         f"total {extra['brti_gaps']['seconds'].sum():.0f} s |",
         f"| late-delivery (stall) intervals | {len(extra['late'])}, total {extra['late']['seconds'].sum():.0f} s |",
         f"| book: new connections / seq gaps / negative levels | {stats.get('new_connections')} / "
         f"{stats.get('seq_gaps')} / {stats.get('neg_level_events')} |",
         f"| book vs ticker agreement (bid & ask, valid book, before close) | {stats.get('agree_both', float('nan')):.4%} "
         f"of {stats.get('checks_valid', 0):,} |",
         f"| strike chain `floor_strike[i] == expiration_value[i-1]` | {int(ch.sum())}/{len(ch)} |",
         f"| final streamed `settle_avg` − `expiration_value`: n / mean / std / max abs | {len(sd)} / {sd.mean():.3f} / "
         f"{sd.std():.3f} / {sd.abs().max():.3f} |",
         f"| official rule from stream (1 s ticks T−60…T−1, half-up cents) == `expiration_value` | "
         f"{int((so.abs() < 0.005).sum())}/{len(so)} |"]
    if off is not None:
        o = off["offset_ms"].dropna()
        L.append(f"| clock offset Kalshi − PC (ms): median / p5 / p95 | {o.median():.0f} / {o.quantile(.05):.0f} / "
                 f"{o.quantile(.95):.0f} |")
    L += ["", "## Markets", "",
          "| ticker | open UTC | cov_book | cov_brti | coverage | usable | strike chain | settle_avg − exp |",
          "|---|---|---|---|---|---|---|---|"]
    for r in q.itertuples(index=False):
        L.append(f"| {r.ticker} | {_fmt_ts(r.open_ms)} | {r.cov_book:.3f} | {r.cov_brti:.3f} | {r.coverage:.3f} | "
                 f"{'yes' if r.usable else 'no'} | {'' if pd.isna(r.strike_chain_ok) else ('ok' if r.strike_chain_ok else 'MISMATCH')} | "
                 f"{'' if pd.isna(r.settle_avg_diff) else f'{r.settle_avg_diff:+.2f}'} |")
    for name, title in (("brti_gaps", "BRTI gaps"), ("late", "Late-delivery intervals (stalls)")):
        iv = extra[name]
        L += ["", f"## {title} ({len(iv)})", ""]
        if len(iv):
            L += ["| start | end | seconds |", "|---|---|---|"]
            for r in iv.sort_values("seconds", ascending=False).head(20).itertuples(index=False):
                L.append(f"| {_fmt_ts(r.start_ms)} | {_fmt_ts(r.end_ms)} | {r.seconds:.1f} |")
            if len(iv) > 20:
                L.append(f"| … {len(iv) - 20} more | | |")
    bi = extra["book_invalid"]
    L += ["", f"## Book-invalid intervals within market life ({len(bi)})", ""]
    if len(bi):
        L += ["| ticker | start | end | seconds |", "|---|---|---|---|"]
        for r in bi.sort_values("seconds", ascending=False).head(20).itertuples(index=False):
            L.append(f"| {r.ticker} | {_fmt_ts(r.start_ms)} | {_fmt_ts(r.end_ms)} | {r.seconds:.1f} |")
    L += ["", f"![quality](quality_{day}.png)", ""]
    (out / f"quality_{day}.md").write_text("\n".join(L), encoding="utf-8")

    fig, axes = plt.subplots(2, 1, figsize=(12, 6.5), gridspec_kw={"height_ratios": [2, 1]})
    x = pd.to_datetime(q["open_ms"], unit="ms")
    colors = np.where(q["usable"], "#2a7", "#d55")
    axes[0].bar(x, q["coverage"], width=pd.Timedelta(minutes=13), align="edge", color=colors)
    axes[0].axhline(cfg.data.usable_min_coverage, color="k", lw=0.8, ls="--")
    axes[0].set(title=f"{day}: per-market coverage (green = usable)", ylabel="coverage", ylim=(0, 1.02))
    b5 = extra["b5"]
    lat = (b5["recv_ts_ms"] - b5["received_at"]).astype(float)
    axes[1].plot(pd.to_datetime(b5["ts_ms"], unit="ms"), lat / 1000, lw=0.5, color="#47a")
    for iv in extra["late"].itertuples(index=False):
        axes[1].axvspan(pd.to_datetime(iv.start_ms, unit="ms"), pd.to_datetime(iv.end_ms, unit="ms"), color="#d55", alpha=0.3)
    axes[1].set(ylabel="recv − received_at (s)", title="BRTI delivery (PC clock, uncorrected); red = late intervals")
    for ax in axes:
        ax.set_xlim(pd.to_datetime(lo, unit="ms"), pd.to_datetime(hi, unit="ms"))
    fig.tight_layout()
    fig.savefig(out / f"quality_{day}.png", dpi=100)
    plt.close(fig)
    return out / f"quality_{day}.md"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--date")
    g.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config()
    ds = days(cfg) if args.all else [args.date]
    allq = []
    for day in ds:
        q, extra = market_quality(day, cfg)
        allq.append(q)
        print(f"[quality] {day}: {int(q['usable'].sum())}/{len(q)} usable -> {write_day_report(day, q, extra, cfg)}")
    path = cfg.paths.parquet_dir / "market_quality.parquet"
    old = pd.read_parquet(path) if path.exists() and not args.all else None
    new = pd.concat(allq, ignore_index=True)
    if old is not None:
        new = pd.concat([old[~old["day"].isin(ds)], new], ignore_index=True)
    # a market listed on two days (recording across midnight) keeps its better-covered row
    new = new.sort_values("coverage", ascending=False).drop_duplicates("ticker")
    new.sort_values("open_ms").to_parquet(path, index=False)
    print(f"[quality] {int(new['usable'].sum())}/{len(new)} usable markets -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
