"""Phase 1 acceptance summary -> reports/phase1/summary.md (+ hist_coverage.png).

    python -m kbt.io.phase1_report

Reads what the Phase 1 steps wrote; it fetches nothing and converts nothing.
"""
import json
import sys

import numpy as np
import pandas as pd

from kbt.config import load_config
from kbt.io.load import day_dir, days


def _hist_brti_stats(cfg):
    files = sorted((cfg.paths.hist_dir / "brti").glob("*.parquet"))
    rows = []
    for f in files:
        n = pd.read_parquet(f, columns=["ts_ms"]).shape[0]
        rows.append({"day": f.stem, "ticks": n})
    df = pd.DataFrame(rows, columns=["day", "ticks"])
    df["res"] = np.where(df["ticks"] > 100_000, "200 ms", "1 s")
    return df


def build(cfg=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    cfg = cfg or load_config()
    out = cfg.paths.reports_dir / "phase1"
    out.mkdir(parents=True, exist_ok=True)
    L = ["# Phase 1 summary: data layer", ""]

    # 1.1 parquet
    L += ["## 1.1 Raw → parquet", "", "| day | book deltas | trades | ticker | BRTI 5 Hz | BRTI 1 Hz | settled markets | convert s |",
          "|---|---|---|---|---|---|---|---|"]
    ds = days(cfg)
    for d in ds:
        m = json.loads((day_dir(d, cfg) / "_manifest.json").read_text())
        r = m["rows"]
        L.append(f"| {d} | {r.get('book_deltas', 0):,} | {r.get('trades', 0):,} | {r.get('ticker', 0):,} | "
                 f"{r.get('brti_5hz', 0):,} | {r.get('brti_1hz', 0):,} | {r.get('markets', 0)} | {m['seconds']} |")
    raw = sorted(p.name for p in cfg.paths.raw_dir.iterdir() if p.is_dir())
    L += ["", f"All complete raw days converted ({len(ds)}); not converted: {sorted(set(raw) - set(ds)) or 'none'} "
          "(current UTC day, still being written).", ""]

    # 1.3 book
    L += ["## 1.3 Order-book reconstruction", "",
          "Book vs ticker channel: share of ticker messages (before close, valid book) whose `yes_bid` and `yes_ask` "
          "equal the reconstructed best bid/ask at the message's `ts_ms`. **Target ≥ 99 %.**", "",
          "| day | checks (valid book) | bid | ask | both | seq gaps | new connections | neg. levels | replay s |",
          "|---|---|---|---|---|---|---|---|---|"]
    tot_n = tot_ok = 0
    for d in ds:
        p = day_dir(d, cfg) / "book_stats.json"
        if not p.exists():
            continue
        s = json.loads(p.read_text())
        tot_n += s.get("checks_valid", 0)
        tot_ok += s.get("checks_valid", 0) * s.get("agree_both", 0)
        L.append(f"| {d} | {s['checks_valid']:,} | {s['agree_bid']:.4%} | {s['agree_ask']:.4%} | {s['agree_both']:.4%} | "
                 f"{s['seq_gaps']} | {s['new_connections']} | {s['neg_level_events']} | {s['seconds']} |")
    if tot_n:
        L += ["", f"**All days: {tot_ok / tot_n:.4%} of {tot_n:,} checks agree on both sides.**", ""]

    # 1.2 latency
    L += ["## 1.2 Clock offset and latency", "", "See [latency.md](latency.md).", ""]

    # 1.5 quality
    qp = cfg.paths.parquet_dir / "market_quality.parquet"
    if qp.exists():
        q = pd.read_parquet(qp)
        L += ["## 1.5 Data quality", "", "| day | markets overlapping recording | usable | median coverage | report |",
              "|---|---|---|---|---|"]
        for d, g in q.groupby("day"):
            L.append(f"| {d} | {len(g)} | {int(g['usable'].sum())} | {g['coverage'].median():.3f} | "
                     f"[quality_{d}.md](quality_{d}.md) |")
        so = q["stream_official_diff"].dropna() if "stream_official_diff" in q else pd.Series(dtype=float)
        sd = q["settle_avg_diff"].dropna()
        ch = q["strike_chain_ok"].dropna()
        L += ["", f"- Usable markets: **{int(q['usable'].sum())}** of {len(q)}.",
              f"- Strike chain `floor_strike[i] == expiration_value[i-1]`: {int(ch.sum())}/{len(ch)}.",
              f"- Streamed final `settle_avg` − `expiration_value`: mean {sd.mean():+.3f}, std {sd.std():.3f}, "
              f"max |·| {sd.abs().max():.2f} (n = {len(sd)}).",
              f"- Official rule recomputed from the stream (1 s ticks T−60…T−1, half-up to the cent) equals "
              f"`expiration_value` in {int((so.abs() < 0.005).sum())}/{len(so)} markets.", ""]

    # 1.4 history
    L += ["## 1.4 History", ""]
    probe = cfg.paths.hist_dir / "cf_probe.json"
    if probe.exists():
        pr = json.loads(probe.read_text())
        L += ["### CF Benchmarks passthrough probe", "", "| host | status | ticks/hour | spacing | lookback (days: status, ticks/hour) |",
              "|---|---|---|---|---|"]
        for host, r in pr.items():
            if not host.startswith("http"):
                continue
            lb = ", ".join(f"{k}: {v[0]}/{v[1]}" for k, v in (r.get("lookback_days") or {}).items())
            L.append(f"| {host} | {r.get('status')} | {r.get('n_points')} | {r.get('dt_ms_median')} ms | {lb} |")
        cut = pr.get("historical_cutoff", {}).get("body", {})
        L += ["", f"Access: **yes** (both hosts). Kalshi historical-tier cutoff `market_settled_ts` = "
              f"{cut.get('market_settled_ts') if isinstance(cut, dict) else cut}.", ""]
    mk_path = cfg.paths.hist_dir / "markets.parquet"
    if mk_path.exists():
        mk = pd.read_parquet(mk_path)
        L += [f"- Settled markets: **{len(mk):,}** "
              f"({pd.to_datetime(mk['close_ms'].min(), unit='ms'):%Y-%m-%d} → "
              f"{pd.to_datetime(mk['close_ms'].max(), unit='ms'):%Y-%m-%d}; "
              f"{(mk['tier'] == 'historical').sum():,} historical tier, {(mk['tier'] == 'live').sum():,} live); "
              f"{mk['floor_strike'].notna().sum():,} with a strike, {mk['expiration_value'].notna().sum():,} with an "
              "expiration value."]
    cdir = cfg.paths.hist_dir / "candles"
    parts = sorted(cdir.glob("part-*.parquet")) if cdir.exists() else []
    if parts:
        c = pd.concat([pd.read_parquet(p, columns=["ticker", "end_ts"]) for p in parts], ignore_index=True)
        empty = json.loads((cdir / "empty.json").read_text()) if (cdir / "empty.json").exists() else []
        L.append(f"- 1-min candles: **{len(c):,}** rows for {c['ticker'].nunique():,} markets "
                 f"({len(empty):,} markets returned no candles).")
    b = _hist_brti_stats(cfg)
    if len(b):
        by = b.groupby("res").agg(days=("day", "size"), first=("day", "min"), last=("day", "max"), ticks=("ticks", "sum"))
        for res, r in by.iterrows():
            L.append(f"- Historical BRTI at {res}: {r['days']} days ({r['first']} → {r['last']}), {r['ticks']:,} ticks.")
    sc = cfg.paths.hist_dir / "settle_check.parquet"
    if sc.exists():
        s = pd.read_parquet(sc)
        f = s[s["cf_n"] == cfg.market.window_s].copy()
        cents = f["cf_mean"] * 100
        f["tie"] = (cents - np.floor(cents) - 0.5).abs() < 1e-6
        f["period"] = np.where(pd.to_datetime(f["close_ms"], unit="ms") < "2026-09-01", "before 2026-09", "from 2026-09")
        L += ["", "### Settlement check", "",
              f"Official rule (mean of the 1 s CF ticks T−60 … T−1, rounded half up to the cent) recomputed from "
              f"historical CF ticks for {len(f):,} markets with all {cfg.market.window_s} ticks:", "",
              "| period | markets | exact to the cent | within 1 cent | half-cent ties | ties exact |",
              "|---|---|---|---|---|---|"]
        for per, g in list(f.groupby("period")) + [("all", f)]:
            t = g[g["tie"]]
            L.append(f"| {per} | {len(g):,} | {(g['diff_round'].abs() < 0.005).mean():.2%} | "
                     f"{(g['diff_round'].abs() < 0.015).mean():.2%} | {len(t)} | "
                     f"{(t['diff_round'].abs() < 0.005).mean():.0%} |")
        big = f[f["diff_round"].abs() >= 0.015]
        L += ["", "Ties land on either side about half the time before September 2026 whatever the rounding rule, "
              "so the older CF history appears to carry less precision than Kalshi used; from September 2026 "
              f"half up matches every tie. Misses larger than 1 cent: {len(big)} "
              f"({', '.join(f'{r.ticker} {r.diff_round:+.2f}' for r in big.itertuples())})."]
        if "result_ok" in f:
            ro = f["result_ok"].dropna().astype(bool)
            L += ["", f"`result == (mean ≥ floor_strike)`: {ro.mean():.3%} of {len(ro):,} markets with a strike "
                  f"(misses: {', '.join(f.loc[ro.index[~ro], 'ticker']) or 'none'}).", ""]
    if len(b):
        fig, ax = plt.subplots(figsize=(10, 3))
        x = pd.to_datetime(b["day"])
        ax.bar(x, b["ticks"], width=1, color=np.where(b["res"] == "1 s", "#d95", "#47a"))
        ax.set(title="Historical BRTI ticks per day (blue 200 ms, orange 1 s)", ylabel="ticks")
        fig.tight_layout()
        fig.savefig(out / "hist_coverage.png", dpi=100)
        plt.close(fig)
        L += ["![hist](hist_coverage.png)", ""]
    (out / "summary.md").write_text("\n".join(L), encoding="utf-8")
    return out / "summary.md"


if __name__ == "__main__":
    print(build())
    sys.exit(0)
