"""R6: lead-lag between the Kalshi book and BRTI, in exchange time.

    python -m kbt.research.leadlag

Recorded train days, usable markets, tau in [61, 880] s (before the settlement window, so fair
value moves only with S), on a 200 ms grid. Book mid = book_top as of t (bins labelled by their
end). fair_t = fair_yes(S_t) with sigma fixed per market (sigma_hat at the market's start), so its
changes come from BRTI only. BRTI timing: CF source time (`ts_ms`) and arrival at Kalshi
(`received_at`), the earliest any participant could act on it.

  * cross-correlation corr(dmid_t, dfair_{t-k}) for k = -5 s .. +5 s (k > 0: BRTI leads);
  * distributed-lag OLS dmid_t = sum_k b_k dfair_{t-k}, k = -2 s .. +5 s; the cumulative sum of b_k up to
    lag K is the share of a BRTI-driven fair move that is in the mid K later.
"""
import sys

import numpy as np
import pandas as pd

from kbt.config import load_config
from kbt.model.pricing import fair_yes, model_kwargs
from kbt.research.common import BLUE, GRID, MUTED, ORANGE, md_table, out_dir, plt_setup, write_section
from kbt.research.panel import rec_panel, recorded_split

STEP_MS = 200
MAX_LAG = 25          # steps (5 s)
DL_LO, DL_HI = -10, 25


def market_series(m, bt, src, rcv, sigma, cfg):
    t = np.arange(m.close_ms - 880_000, m.close_ms - 61_000 + 1, STEP_MS, dtype="int64")
    g = bt[bt.ticker == m.ticker]
    i = np.searchsorted(g.ts_ms.to_numpy(), t, side="right") - 1
    ok = i >= 0
    mid = np.full(len(t), np.nan)
    gi = i[ok]
    valid = g.valid.to_numpy()[gi]
    mid[ok] = np.where(valid, (g.bid_px_1.to_numpy()[gi] + g.ask_px_1.to_numpy()[gi]) / 2, np.nan)
    kw = model_kwargs(cfg)
    out = {"mid": mid}
    for name, (ts, val) in (("src", src), ("rcv", rcv)):
        j = np.searchsorted(ts, t, side="right") - 1
        S = np.where(j >= 0, val[np.maximum(j, 0)], np.nan)
        out[name] = fair_yes(S, m.strike, t, m.close_ms, sigma, 0.0, 0, **kw)
    return out


def _xcorr(dm, df):
    """Pooled corr(dm_t, df_{t-k}) per lag, pairs only within a market."""
    res = {}
    for k in range(-MAX_LAG, MAX_LAG + 1):
        a, b = [], []
        for x, y in zip(dm, df):
            if k >= 0:
                a.append(x[k:]), b.append(y[:len(y) - k])
            else:
                a.append(x[:len(x) + k]), b.append(y[-k:])
        a, b = np.concatenate(a), np.concatenate(b)
        ok = np.isfinite(a) & np.isfinite(b)
        res[k] = np.corrcoef(a[ok], b[ok])[0, 1]
    return pd.Series(res)


def _distributed_lag(dm, df):
    rows_y, rows_X = [], []
    lags = np.arange(DL_LO, DL_HI + 1)
    for x, y in zip(dm, df):
        n = len(x)
        idx = np.arange(DL_HI, n + DL_LO)          # t such that t-k in range for all k
        if len(idx) == 0:
            continue
        X = np.column_stack([y[idx - k] for k in lags])
        rows_y.append(x[idx])
        rows_X.append(X)
    Y, X = np.concatenate(rows_y), np.vstack(rows_X)
    ok = np.isfinite(Y) & np.isfinite(X).all(axis=1)
    b, *_ = np.linalg.lstsq(X[ok], Y[ok], rcond=None)
    return pd.Series(b, index=lags), int(ok.sum())


def run(cfg=None, log=print):
    cfg = cfg or load_config()
    plt = plt_setup()
    out = out_dir(cfg)
    train, _ = recorded_split(cfg)
    P = rec_panel(cfg, log=log)
    sig0 = P.sort_values("t_ms").groupby("ticker").sigma_hat.first()
    mk = P.groupby("ticker").agg(day=("day", "first"), close_ms=("close_ms", "first"),
                                 strike=("strike", "first")).reset_index()
    series = {"src": ([], []), "rcv": ([], [])}
    arrival = []
    for day, dm in mk.groupby("day"):
        d = cfg.paths.parquet_dir / day
        bt = pd.read_parquet(d / "book_top.parquet", columns=["ts_ms", "ticker", "valid", "bid_px_1", "ask_px_1"])
        bt = bt[bt.ticker.isin(dm.ticker)].sort_values("ts_ms", kind="stable")
        bt["ticker"] = bt.ticker.astype(str)
        b5 = pd.read_parquet(d / "brti_5hz.parquet", columns=["ts_ms", "value", "received_at"])
        arrival.append((b5.received_at - b5.ts_ms).to_numpy())
        src = b5.sort_values("ts_ms")
        rcv = b5.sort_values("received_at")
        for m in dm.itertuples():
            s = market_series(m, bt, (src.ts_ms.to_numpy(), src.value.to_numpy()),
                              (rcv.received_at.to_numpy(), rcv.value.to_numpy()), sig0[m.ticker], cfg)
            dmid = np.diff(s["mid"])
            for name in ("src", "rcv"):
                series[name][0].append(dmid)
                series[name][1].append(np.diff(s[name]))
    arrival = np.concatenate(arrival)
    xc = {k: _xcorr(*v) for k, v in series.items()}
    dl = {k: _distributed_lag(*v) for k, v in series.items()}
    cum = {k: v[0].cumsum() for k, v in dl.items()}

    fig, axes = plt.subplots(1, 2, figsize=(12, 4.4))
    for (name, lab), col in zip((("src", "BRTI by CF source time"), ("rcv", "BRTI by arrival at Kalshi")),
                                (BLUE, ORANGE)):
        axes[0].plot(xc[name].index * STEP_MS / 1000, xc[name].values, color=col, lw=2, marker="o", ms=3, label=lab)
        axes[1].plot(cum[name].index * STEP_MS / 1000, cum[name].values, color=col, lw=2, marker="o", ms=3, label=lab)
    axes[0].axvline(0, color=GRID, lw=1, zorder=0)
    axes[0].set_xlabel("lag k (s); k > 0: BRTI change k earlier")
    axes[0].set_ylabel("corr(Δmid_t, Δfair_{t−k})")
    axes[0].set_title("R6: cross-correlation, 200 ms steps")
    axes[1].axvline(0, color=GRID, lw=1, zorder=0)
    axes[1].axhline(1, color=MUTED, lw=1, ls="--")
    axes[1].set_xlabel("time after the BRTI change (s)")
    axes[1].set_ylabel("cumulative Σ b_k")
    axes[1].set_title("R6: share of a BRTI-driven fair move in the mid")
    for ax in axes:
        ax.grid(color=GRID, lw=0.6)
        ax.legend(frameon=False, fontsize=8)
    fig.tight_layout()
    fig.savefig(out / "r6_leadlag.png", dpi=130)
    plt.close(fig)

    marks = [0, 1, 2, 5, 10, 25]
    T = pd.DataFrame({f"{lab}": [cum[name].loc[k] for k in marks] for name, lab in
                      (("src", "by CF source time"), ("rcv", "by arrival at Kalshi"))},
                     index=[f"{k * STEP_MS} ms" for k in marks])
    T.index.name = "time after BRTI change"
    peak = {k: int(v.idxmax()) for k, v in xc.items()}
    n_markets = len(mk)
    lat = np.percentile(arrival, [50, 90, 99])
    L = ["## R6: lead-lag between the book and BRTI", "",
         f"{n_markets} usable markets on recorded train days {train}, τ ∈ [61, 880] s, 200 ms grid, "
         f"{dl['src'][1]:,} usable steps. fair = fair_yes with σ fixed per market, so Δfair is BRTI only. "
         f"BRTI reaches Kalshi {lat[0]:.0f} ms after its CF source time at the median (p90 {lat[1]:.0f}, "
         f"p99 {lat[2]:.0f} ms).", "",
         "![lead-lag](r6_leadlag.png)", "",
         f"Peak cross-correlation: lag **{peak['src'] * STEP_MS} ms** after CF source time "
         f"(corr {xc['src'].max():.3f}), **{peak['rcv'] * STEP_MS} ms** after arrival at Kalshi "
         f"(corr {xc['rcv'].max():.3f}). Correlation at lag 0 / +200 / +400 / +1000 ms "
         f"(arrival time): {xc['rcv'].loc[0]:.3f} / {xc['rcv'].loc[1]:.3f} / {xc['rcv'].loc[2]:.3f} / "
         f"{xc['rcv'].loc[5]:.3f}.", "",
         "Cumulative response of the mid to a BRTI-driven fair change (distributed-lag OLS, lags −2 s … +5 s; "
         "1.0 = fully priced in):", ""]
    L += md_table(T, {c: ".3f" for c in T.columns})
    summary = {"peak_lag_ms_src": peak["src"] * STEP_MS, "peak_lag_ms_rcv": peak["rcv"] * STEP_MS,
               "cum_rcv": {f"{k * STEP_MS}": float(cum["rcv"].loc[k]) for k in marks},
               "cum_src": {f"{k * STEP_MS}": float(cum["src"].loc[k]) for k in marks},
               "arrival_ms_p50": float(lat[0]), "markets": n_markets}
    write_section(cfg, "r6", L, summary)
    log(f"[R6] peak lag src {peak['src'] * STEP_MS} ms, rcv {peak['rcv'] * STEP_MS} ms; cumulative (rcv) "
        + ", ".join(f"{k * STEP_MS}ms {cum['rcv'].loc[k]:.2f}" for k in marks))
    return summary


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
