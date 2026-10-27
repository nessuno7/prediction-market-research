"""Phase 3 evaluation -> reports/phase3/vol_forecast.md + seasonality.png + daily_vol.png.

    python -m kbt.model.vol_eval

Checkpoints: every settled history market closing before research.holdout_start, at each
tau in vol.checkpoints_s. Target: weighted realized variance over the market's remaining
window (vol.realized_target). Forecasters needing a fit are refit every day on all earlier
days (rolling origin, expanding window); all are scored only after vol.warmup_days.
The market-implied sigma comes from the 1-min candle quotes (bid/ask close) at t, so it is
coarse; Phase 4 redoes it on the recorded tick books.
"""
import sys
import time

import numpy as np
import pandas as pd

from kbt.config import load_config
from kbt.io.hist_fetch import load_candles
from kbt.model import vol
from kbt.model.implied import REASONS, implied_sigma
from kbt.model.pricing import model_kwargs

SEC_PER_YEAR = 31_536_000
INK, MUTED, GRID = "#1f1f1e", "#6b6a66", "#e6e5e1"
BLUE, ORANGE = "#256abf", "#eb6834"


def ann(var):
    """Per-second variance -> annualized vol in %."""
    return np.sqrt(np.asarray(var) * SEC_PER_YEAR) * 100


def eval_rows(h, cfg, log=print, taus=None):
    mk = pd.read_parquet(cfg.paths.hist_dir / "markets.parquet")
    mk = mk.dropna(subset=["close_ms", "floor_strike"])
    mk["close_s"] = (mk["close_ms"].astype("int64") // 1000).to_numpy()
    hold = int(pd.Timestamp(cfg.research.holdout_start, tz="UTC").timestamp())
    end = h.t0 + h.n_days * vol.DAY_S
    taus = np.array(taus if taus is not None else cfg.vol.checkpoints_s)
    mk = mk[(mk.close_s - taus.max() >= h.t0 + 60) & (mk.close_s < min(hold, end))]
    rows = pd.concat([pd.DataFrame({"ticker": mk.ticker.to_numpy(), "close_s": mk.close_s.to_numpy(),
                                    "strike": mk.floor_strike.to_numpy(), "tau_s": tau,
                                    "t_s": mk.close_s.to_numpy() - tau}) for tau in taus], ignore_index=True)
    rows["day"] = h.day_of(rows.t_s)
    rv, cov, w2, w4 = vol.realized_target(h, rows.t_s, rows.close_s, cfg.market.window_s,
                                          cfg.market.settle_end_offset_s)
    rows["rv"], rows["cov"], rows["w2"], rows["w4"] = rv, cov, w2, w4
    n0 = len(rows)
    rows = rows[(rows["cov"] >= cfg.vol.min_target_coverage) & (rows.rv > 0)].reset_index(drop=True)
    log(f"[eval] {len(mk)} markets, {n0} checkpoints, {len(rows)} with target coverage >= "
        f"{cfg.vol.min_target_coverage}")
    return rows


def add_implied(h, rows, cfg, log=print):
    """sigma_imp from the candle mid at t (quotes at the end of the minute ending at t)."""
    c = load_candles(cfg)[["ticker", "end_ts", "yes_bid_close", "yes_ask_close"]]
    c = c.rename(columns={"end_ts": "t_s"})
    rows = rows.merge(c, on=["ticker", "t_s"], how="left")
    bid, ask = rows.yes_bid_close.to_numpy(), rows.yes_ask_close.to_numpy()
    S = h.v[rows.t_s.to_numpy() - h.t0]
    W, off = cfg.market.window_s, cfg.market.settle_end_offset_s
    grid = rows.close_s.to_numpy()[:, None] + off - (W - 1) + np.arange(W)[None, :]
    seen = grid <= rows.t_s.to_numpy()[:, None]
    vals = h.v[np.clip(grid - h.t0, 0, len(h.v) - 1)]
    n_obs = seen.sum(axis=1)
    ssum = np.where(seen, vals, 0.0).sum(axis=1)
    im = cfg.model.implied
    kw = model_kwargs(cfg)
    sig, why = implied_sigma((bid + ask) / 2, S, rows.strike.to_numpy(), rows.t_s.to_numpy() * 1000,
                             rows.close_s.to_numpy() * 1000, ssum, n_obs, spread=ask - bid,
                             min_abs_z=im.min_abs_z, p_min=im.p_min, p_max=im.p_max, max_spread=im.max_spread, **kw)
    no_quote = ~(np.isfinite(bid) & np.isfinite(ask))
    sig[no_quote] = np.nan
    rows["sigma_imp"] = sig
    rows["imp_reason"] = np.where(no_quote, "no_candle", np.array(REASONS)[why])
    rows["S"] = S
    rows["n_obs"], rows["ssum"] = n_obs, ssum
    log(f"[eval] implied sigma valid for {np.isfinite(sig).mean():.1%} of checkpoints")
    return rows.rename(columns={"yes_bid_close": "bid", "yes_ask_close": "ask"})


def forecasters(h, cfg):
    sd = cfg.vol.seasonality_days
    hl = cfg.vol.ewma_half_lives_min
    fs = [vol.Constant(h, cfg.vol.constant_lookback_h)]
    fs += [vol.EWMA(h, x) for x in hl]
    fs += [vol.EWMA(h, x, season=s, season_days=sd) for s in ("all", "daytype") for x in hl if x >= 5]
    hars = [vol.HAR(h, cfg.vol.har_windows_min, season=s, season_days=sd) for s in (None, "all", "daytype")]
    fs += hars
    fs += [vol.Implied(h, hars[2]), vol.Blend(h, vol.HAR(h, cfg.vol.har_windows_min, "daytype", sd))]
    return fs


def run_forecasts(fs, rows, cfg, log=print):
    first = int(rows.day.min()) + cfg.vol.warmup_days
    score = rows.day >= first
    out = pd.DataFrame(index=rows.index)
    for f in fs:
        t0 = time.perf_counter()
        if not f.needs_fit:
            out[f.name] = f.forecast(rows)
        else:
            col = np.full(len(rows), np.nan)
            for d in np.unique(rows.day[score]):
                train = rows[(rows.day < d) & (rows.day >= rows.day.min() + 2)]
                test = rows.index[rows.day == d]
                col[test] = f.fit(train).forecast(rows.loc[test])
            out[f.name] = col
        log(f"[eval] {f.name}: {time.perf_counter() - t0:.1f}s")
    return out[score.to_numpy()], rows[score].reset_index(drop=True)


def _day_clustered_se(x, day):
    g = pd.Series(x).groupby(np.asarray(day)).mean()
    return g.std(ddof=1) / np.sqrt(len(g))


def build(cfg=None, log=print):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    cfg = cfg or load_config()
    out = cfg.paths.reports_dir / "phase3"
    out.mkdir(parents=True, exist_ok=True)
    t_start = time.perf_counter()
    h = vol.load_history(cfg)
    rows = add_implied(h, eval_rows(h, cfg, log), cfg, log)
    fs = forecasters(h, cfg)
    F, R = run_forecasts(fs, rows, cfg, log)
    F = F.reset_index(drop=True)
    names = list(F.columns)
    common = np.isfinite(F.to_numpy()).all(axis=1)
    F, R = F[common].reset_index(drop=True), R[common].reset_index(drop=True)
    taus = [int(t) for t in sorted(R.tau_s.unique(), reverse=True)]
    Q = pd.DataFrame({n: vol.qlike(R.rv.to_numpy(), F[n].to_numpy() ** 2) for n in names})

    table = pd.DataFrame({f"τ={t}": Q[R.tau_s == t].mean() for t in taus})
    table["all"] = Q.mean()
    table = table.sort_values("all")
    market = {f.name for f in fs if f.uses_market}
    # The default must be BRTI-only: Phase 4 tests whether the model adds information beyond the market.
    best = next(n for n in table.index if n not in market)
    se = {n: _day_clustered_se(Q[n] - Q[best], R.day) for n in names}
    bias = {n: np.mean(F[n] ** 2) / np.mean(R.rv) for n in names}
    rmse = {n: np.sqrt(np.mean((ann(F[n] ** 2) - ann(R.rv)) ** 2)) for n in names}

    imp = np.isfinite(R.sigma_imp.to_numpy())
    Qi = pd.DataFrame({"implied (raw)": vol.qlike(R.rv[imp], R.sigma_imp[imp] ** 2)})
    for n in names:
        Qi[n] = Q.loc[imp, n].to_numpy()
    sub = pd.DataFrame({f"τ={t}": Qi[(R.tau_s[imp] == t).to_numpy()].mean() for t in taus})
    sub["all"] = Qi.mean()
    sub = sub.sort_values("all")
    ratio = R.sigma_imp[imp] / F.loc[imp, best]

    # SE(sigma_hat) by tau for the chosen forecaster: raw std of log(sqrt(RV)/sigma_hat) and with the
    # Gaussian sampling noise of RV removed (Var log sqrt RV ~ sum w^4 / (2 (sum w^2)^2)).
    se_rows = []
    for t in taus:
        m = (R.tau_s == t).to_numpy()
        e = np.log(np.sqrt(R.rv[m]) / F.loc[m, best])
        noise = np.mean(R.w4[m] / (2 * R.w2[m] ** 2))
        se_rows.append((t, m.sum(), e.mean(), e.std(), np.sqrt(noise), np.sqrt(max(e.var() - noise, 0))))

    # plots
    plt.rcParams.update({"font.size": 10, "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": MUTED,
                         "ytick.color": MUTED, "axes.spines.top": False, "axes.spines.right": False})
    hold_day = (int(pd.Timestamp(cfg.research.holdout_start, tz="UTC").timestamp()) - h.t0) // vol.DAY_S
    sv = vol.slot_variance(h)[:hold_day]
    wk = h.weekend()[:hold_day]
    fig, ax = plt.subplots(figsize=(11, 4.6))
    x = np.arange(vol.SLOTS) / 4
    for sel, lab, c in ((~wk, "weekdays", BLUE), (wk, "weekends", ORANGE)):
        prof = ann(np.nanmedian(sv[sel], axis=0))
        ax.step(x, prof, where="post", color=c, lw=2, label=f"{lab} ({sel.sum()} days)")
    ax.set_ylim(top=ax.get_ylim()[1] * 1.1)
    for hh, lab, ha in ((13.5, "13:30 US cash open ", "right"), (14, " 14:00", "left"), (20, " 20:00 US close", "left")):
        ax.axvline(hh, color=GRID, lw=1, zorder=0)
        ax.text(hh, ax.get_ylim()[1] * 0.97, lab, color=MUTED, fontsize=8, va="top", ha=ha)
    ax.set_xlim(0, 24)
    ax.set_xticks(range(0, 25, 2))
    ax.set_xlabel("UTC hour (quarter-hour slots)")
    ax.set_ylabel("median realized vol, annualized (%)")
    ax.set_title(f"Intraday seasonality of 1-s BRTI vol, history before {cfg.research.holdout_start}",
                 color=INK, loc="left")
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.legend(frameon=False, loc="upper left")
    fig.tight_layout()
    fig.savefig(out / "seasonality.png", dpi=130)
    plt.close(fig)

    dv = h.mrv[: h.n_days * 1440].reshape(h.n_days, 1440).sum(1) / np.maximum(
        h.mcnt[: h.n_days * 1440].reshape(h.n_days, 1440).sum(1), 1)
    dates = pd.to_datetime(h.t0 + np.arange(h.n_days) * vol.DAY_S, unit="s")
    fig, ax = plt.subplots(figsize=(11, 3.6))
    ax.plot(dates, ann(dv), color=BLUE, lw=1.5)
    ax.axvspan(dates[min(hold_day, h.n_days - 1)], dates[-1], color=GRID, zorder=0)
    ax.text(dates[min(hold_day, h.n_days - 1)], ax.get_ylim()[1] * 0.95, "  holdout (not used)", color=MUTED,
            fontsize=9, va="top")
    ax.set_ylabel("daily realized vol, ann. (%)")
    ax.set_title("Daily realized vol of 1-s BRTI returns", color=INK, loc="left")
    ax.grid(axis="y", color=GRID, lw=0.8)
    fig.tight_layout()
    fig.savefig(out / "daily_vol.png", dpi=130)
    plt.close(fig)

    def fmt_table(t):
        L = ["| forecaster | " + " | ".join(t.columns) + " |", "|---" * (len(t.columns) + 1) + "|"]
        for n, r in t.iterrows():
            L.append(f"| {label(n)} | " + " | ".join(f"{v:.4f}" for v in r) + " |")
        return L

    def label(n):
        s = f"`{n}`" + (" (market)" if n in market else "")
        return f"**{s}**" if n == best else s

    reasons = rows.imp_reason.value_counts(normalize=True)
    days_scored = R.day.nunique()
    L = ["# Phase 3: volatility forecasting", "",
         f"History {pd.to_datetime(h.t0, unit='s'):%Y-%m-%d} … day before **{cfg.research.holdout_start}** "
         "(holdout untouched). "
         f"{R.ticker.nunique():,} markets × τ ∈ {taus} s = **{len(R):,} checkpoints** on {days_scored} scored "
         f"days (first {cfg.vol.warmup_days} days are warm-up only). Rows where any forecaster is undefined "
         f"are dropped so every forecaster is scored on the same set.", "",
         "**Target:** realized variance of 1-s BRTI log returns over the market's remaining window, weighted "
         "like Var[A] in the Phase 2 model (weights = share of settlement ticks still ahead of each return; "
         "Σw² equals the pricing variance factor exactly). **Loss:** QLIKE = RV/v̂ − ln(RV/v̂) − 1, lower is "
         "better. Fitted forecasters (HAR, blend) are refit daily on all earlier days.", "",
         "## Out-of-sample QLIKE by checkpoint", ""]
    L += fmt_table(table)
    top = table.index[0]
    L += ["", f"**Chosen default: `{best}`**, the best forecaster that uses BRTI only. "
          + (f"`{top}` scores {table.loc[best, 'all'] - table.loc[top, 'all']:.4f} lower but reads market "
             "quotes; the default must not, because Phase 4 (R2/R3) tests whether the model adds information "
             "*beyond* the market price. " if top != best else "")
          + "Day-clustered SE of each QLIKE difference vs the default, calibration of the variance level "
          "(mean v̂ / mean RV, 1 = unbiased) and RMSE of annualized vol (points):", "",
          "| forecaster | ΔQLIKE vs default | SE | mean v̂ / mean RV | RMSE vol (pts) |", "|---|---|---|---|---|"]
    for n in table.index:
        d = table.loc[n, "all"] - table.loc[best, "all"]
        L.append(f"| {label(n)} | {d:+.4f} | {se[n]:.4f} | {bias[n]:.3f} | {rmse[n]:.1f} |")
    L += ["", "Forecaster names: `const24h` trailing 24 h; `ewmaN` EWMA of per-minute variance, half-life N min; "
          "`*season` deseasonalized by the median quarter-hour profile of the previous "
          f"{cfg.vol.seasonality_days} days, `*season_wk` with separate weekday/weekend profiles; `HAR` "
          f"log-HAR on RV over {list(cfg.vol.har_windows_min)} min per τ (+ log seasonal factor); "
          "`implied|X` candle-implied σ where identified, else X; `blend` log-linear mix of HAR+season_wk and "
          "implied, fitted per τ.", "",
          "## Where the market-implied σ exists", "",
          f"The candle mid identifies σ at {imp.mean():.1%} of checkpoints. Reasons when it doesn't (all "
          "checkpoints): " + ", ".join(f"{k} {v:.1%}" for k, v in reasons.items()) + ".", "",
          "QLIKE on that subset only:", ""]
    L += fmt_table(sub)
    L += ["", f"σ_imp / σ̂({best}) on that subset: median **{ratio.median():.3f}**, IQR "
          f"{ratio.quantile(0.25):.3f}–{ratio.quantile(0.75):.3f}. A median above 1 means the market prices more vol "
          "than forecast (Phase 4 R4 studies this on tick data). The candle-implied σ has extreme outliers "
          f"(max ratio {ratio.max():.0f}×; mean v̂/RV of `implied|…` above): a minute-close quote is often stale "
          "against BRTI at t, worst at τ ≤ 120 s where the price is very sensitive to S. Raw implied σ is "
          "therefore a poor forecaster on its own, but it still adds a little in the blend.", "",
          f"## SE(σ̂) for {best}", "",
          "e = ln(√RV / σ̂). The raw std includes the sampling noise of RV itself (large for short windows); "
          "the corrected column removes the Gaussian sampling noise and is the forecast error to use for θ in "
          "§3.6 (fat tails make the true noise larger, so the corrected value is conservative).", "",
          "| τ (s) | n | mean e | std e (raw) | RV sampling noise | **SE(σ̂) corrected** |", "|---|---|---|---|---|---|"]
    for t, n, m_, s_, nz, c_ in se_rows:
        L.append(f"| {t} | {n:,} | {m_:+.3f} | {s_:.3f} | {nz:.3f} | **{c_:.3f}** |")
    L += ["", "## Seasonality", "", "![seasonality](seasonality.png)", "", "![daily vol](daily_vol.png)", "",
          f"Runtime {time.perf_counter() - t_start:.0f} s.", ""]
    (out / "vol_forecast.md").write_text("\n".join(L), encoding="utf-8")
    R.assign(**{f"f_{n}": F[n] for n in names}).to_parquet(cfg.paths.hist_dir / "phase3_eval.parquet", index=False)
    log(f"[eval] best {best}; wrote {out / 'vol_forecast.md'}")
    log(table.to_string(float_format=lambda v: f"{v:.4f}"))
    return table, best


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    build()
    return 0


if __name__ == "__main__":
    sys.exit(main())
