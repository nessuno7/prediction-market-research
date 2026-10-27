"""Research panels for Phase 4 (cached under data/research/).

hist_panel   one row per (history market, tau in research.hist_taus_s), markets closing before
             research.holdout_start. Quotes = 1-min candle bid/ask close at t; S = BRTI at t;
             sigma_hat = the Phase 3 default forecaster, out of sample (refit daily on earlier days).
rec_panel    one row per (usable recorded market, second of its life) on recorded *train* days.
             Book = book_top as of t (bins are labelled by their end, so no look-ahead);
             S_known = last 5 Hz BRTI value that had reached Kalshi (received_at <= t);
             S_src = last value by CF source time (ts_ms <= t), for lead-lag;
             observed settlement ticks = 1 Hz ticks T-60..T-1 with received_at <= t.

    python -m kbt.research.panel [--rebuild]

Both carry y (1 = YES), p_model = fair_yes(...) with sigma_hat, mid, bid, ask, spread, and z, the
distance E[A]-K in model standard deviations.
"""
import argparse
import math
import sys

import numpy as np
import pandas as pd

from kbt.config import load_config
from kbt.model import vol
from kbt.model.pricing import fair_yes, mean_var, model_kwargs
from kbt.model.vol_eval import add_implied, eval_rows, forecasters, run_forecasts


def research_dir(cfg):
    d = cfg.paths.hist_dir.parent / "research"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_forecaster(h, cfg):
    name = cfg.vol.default
    for f in forecasters(h, cfg):
        if f.name == name:
            return f
    raise ValueError(f"vol.default {name!r} is not a known forecaster")


def recorded_split(cfg):
    """(train_days, holdout_days) of the converted recorded days."""
    days = sorted(p.name for p in cfg.paths.parquet_dir.iterdir()
                  if p.is_dir() and (p / "book_top.parquet").exists())
    n_hold = math.ceil(len(days) * cfg.research.recorded_holdout_frac)
    return days[: len(days) - n_hold], days[len(days) - n_hold:]


def _model_columns(df, cfg, S_col="S"):
    kw = model_kwargs(cfg)
    args = (df[S_col].to_numpy(), df.strike.to_numpy(), df.t_ms.to_numpy(), df.close_ms.to_numpy(),
            df.sigma_hat.to_numpy(), df.ssum.to_numpy(), df.n_obs.to_numpy())
    df["p_model"] = fair_yes(*args, **kw)
    diff, _, var = mean_var(*args, **{k: kw[k] for k in ("sigma_settle", "drift", "window_s", "end_offset_s")})
    df["z"] = diff / np.sqrt(var)
    df["mid"] = (df.bid + df.ask) / 2
    df["spread"] = df.ask - df.bid
    return df


# ---------------------------------------------------------------- history panel

def build_hist_panel(cfg, log=print):
    h = vol.load_history(cfg)
    rows = add_implied(h, eval_rows(h, cfg, log, cfg.research.hist_taus_s), cfg, log)
    mk = pd.read_parquet(cfg.paths.hist_dir / "markets.parquet")[["ticker", "result", "expiration_value"]]
    rows = rows.merge(mk, on="ticker", how="left")
    W, off = cfg.market.window_s, cfg.market.settle_end_offset_s
    grid = rows.close_s.to_numpy()[:, None] + off - (W - 1) + np.arange(W)[None, :]
    rows["A_cf"] = np.nanmean(h.v[grid - h.t0], axis=1)        # official settlement average from CF ticks
    f = default_forecaster(h, cfg)
    F, R = run_forecasts([f], rows, cfg, log)
    R["sigma_hat"] = F[f.name].to_numpy()
    R = R[np.isfinite(R.sigma_hat) & R.result.isin(["yes", "no"])].reset_index(drop=True)
    R["y"] = (R.result == "yes").astype("int8")
    R["t_ms"], R["close_ms"] = R.t_s * 1000, R.close_s * 1000
    R["S_lag1"] = h.v[R.t_s.to_numpy() - 1 - h.t0]
    R = _model_columns(R, cfg)
    kw = model_kwargs(cfg)
    R["p_model_lag1"] = fair_yes(R.S_lag1.to_numpy(), R.strike.to_numpy(), R.t_ms.to_numpy(), R.close_ms.to_numpy(),
                                 R.sigma_hat.to_numpy(), R.ssum.to_numpy(), R.n_obs.to_numpy(), **kw)
    R["date"] = pd.to_datetime(R.t_s, unit="s").dt.date.astype(str)
    return R


def hist_panel(cfg=None, rebuild=False, log=print):
    cfg = cfg or load_config()
    path = research_dir(cfg) / "hist_panel.parquet"
    if path.exists() and not rebuild:
        return pd.read_parquet(path)
    R = build_hist_panel(cfg, log)
    R.to_parquet(path, index=False)
    log(f"[panel] hist: {len(R):,} rows, {R.ticker.nunique():,} markets, {R.date.nunique()} days -> {path}")
    return R


# ---------------------------------------------------------------- recorded panel

def _asof(t, ts, *cols):
    """Values of cols at the last ts <= t (ts sorted); NaN before the first."""
    i = np.searchsorted(ts, t, side="right") - 1
    ok = i >= 0
    out = []
    for c in cols:
        v = np.full(len(t), np.nan)
        v[ok] = c[i[ok]]
        out.append(v)
    return out


def _market_rows(m, bt, b5_src, b5_rcv, b1, cfg):
    step = cfg.research.rec_step_ms
    t = np.arange(m.open_ms + step, m.close_ms, step, dtype="int64")
    g = bt[bt.ticker == m.ticker]
    ts = g.ts_ms.to_numpy()
    valid, bid, ask, bq, aq = _asof(t, ts, g.valid.to_numpy().astype(float), g.bid_px_1.to_numpy(),
                                    g.ask_px_1.to_numpy(), g.bid_qty_1.to_numpy(), g.ask_qty_1.to_numpy())
    S_known, S_known_src = _asof(t, b5_rcv[0], b5_rcv[1], b5_rcv[2])
    S_src, = _asof(t, b5_src[0], b5_src[1])
    W, off = cfg.market.window_s, cfg.market.settle_end_offset_s
    grid = m.close_ms + (off - (W - 1) + np.arange(W)) * 1000
    tick = b1.set_index("ts_ms").reindex(grid)
    tv, tr = tick.value.to_numpy(), tick.received_at.to_numpy(dtype="float64")
    seen = (tr[None, :] <= t[:, None]) & np.isfinite(tv)[None, :]
    return pd.DataFrame({
        "ticker": m.ticker, "day": m.day, "open_ms": m.open_ms, "close_ms": m.close_ms, "strike": m.floor_strike,
        "y": int(m.result == "yes"), "t_ms": t, "tau_s": (m.close_ms - t) / 1000,
        "valid": valid == 1, "bid": bid, "ask": ask, "bid_qty": bq, "ask_qty": aq,
        "S": S_known, "S_age_ms": t - S_known_src, "S_src": S_src,
        "n_obs": seen.sum(axis=1), "ssum": np.where(seen, np.nan_to_num(tv)[None, :], 0.0).sum(axis=1),
    })


def build_rec_panel(cfg, log=print):
    train, hold = recorded_split(cfg)
    q = pd.read_parquet(cfg.paths.parquet_dir / "market_quality.parquet")
    q = q[q.usable & q.day.isin(train)]
    log(f"[panel] recorded train days {train} (holdout {hold}): {len(q)} usable markets")
    h = vol.load_history(cfg)
    f = default_forecaster(h, cfg).fit(hist_panel(cfg, log=log))
    parts = []
    for day, mk in q.groupby("day"):
        d = cfg.paths.parquet_dir / day
        bt = pd.read_parquet(d / "book_top.parquet", columns=["ts_ms", "ticker", "valid", "bid_px_1", "bid_qty_1",
                                                               "ask_px_1", "ask_qty_1"])
        bt = bt[bt.ticker.isin(mk.ticker)].sort_values("ts_ms", kind="stable")
        bt["ticker"] = bt.ticker.astype(str)
        b5 = pd.read_parquet(d / "brti_5hz.parquet", columns=["ts_ms", "value", "received_at"])
        src = b5.sort_values("ts_ms")
        rcv = b5.sort_values("received_at")
        b1 = pd.read_parquet(d / "brti_1hz.parquet", columns=["ts_ms", "value", "received_at"])
        b1 = b1.drop_duplicates("ts_ms", keep="last")
        for m in mk.itertuples():
            parts.append(_market_rows(m, bt, (src.ts_ms.to_numpy(), src.value.to_numpy()),
                                      (rcv.received_at.to_numpy(), rcv.value.to_numpy(), rcv.ts_ms.to_numpy()),
                                      b1, cfg))
    R = pd.concat(parts, ignore_index=True)
    R["t_s"] = R.t_ms // 1000
    R["close_s"] = R.close_ms // 1000
    R["sigma_hat"] = f.forecast(R)
    R = _model_columns(R, cfg)
    return R


def rec_panel(cfg=None, rebuild=False, log=print):
    cfg = cfg or load_config()
    path = research_dir(cfg) / "rec_panel.parquet"
    if path.exists() and not rebuild:
        return pd.read_parquet(path)
    R = build_rec_panel(cfg, log)
    R.to_parquet(path, index=False)
    log(f"[panel] recorded: {len(R):,} rows, {R.ticker.nunique()} markets -> {path}")
    return R


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rebuild", action="store_true")
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")
    cfg = load_config()
    hist_panel(cfg, rebuild=a.rebuild)
    rec_panel(cfg, rebuild=a.rebuild)
    return 0


if __name__ == "__main__":
    sys.exit(main())
