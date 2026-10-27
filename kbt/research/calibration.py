"""R1-R3: is the market calibrated, is the model, and does the model add information?

    python -m kbt.research.calibration

R1  reliability, Brier, log loss of the market mid vs the outcome, per tau bucket.
R2  the same for p_model (fair_yes with the Phase 3 sigma_hat); log-loss difference model - mid
    with a market-clustered bootstrap CI (negative = model better).
R3  logit P(y) = c + a logit(mid) + b logit(p_model), clustered by market; and an out-of-sample
    test of that blend: fit on the first half of the train days, score on the second half.

History rows use the 1-min candle quote at t and BRTI at t. The last quote of a minute can be
slightly older than t, which would favour the model, so R2 also scores the model with BRTI one
second earlier (`model, S at t-1s`) as a conservative check.
"""
import sys

import numpy as np
import pandas as pd

from kbt.config import load_config
from kbt.research import stats
from kbt.research.common import (BLUE, GRID, INK, MUTED, ORANGE, bucket_labels, md_table, out_dir, plt_setup,
                                 quoted, tau_bucket, write_section)
from kbt.model.pricing import fair_yes, model_kwargs
from kbt.research.common import read_summary
from kbt.research.panel import hist_panel, rec_panel


def _scores(D, cols, nb):
    rows = []
    for b in ["all"] + bucket_labels():
        S = D if b == "all" else D[D.bucket == b]
        if len(S) < 100:
            continue
        r = {"bucket": b, "rows": len(S), "markets": S.ticker.nunique()}
        for name, c in cols.items():
            r[f"LL {name}"] = stats.log_loss(S[c], S.y).mean()
            r[f"Brier {name}"] = stats.brier(S[c], S.y).mean()
        for name, c in cols.items():
            if name == "mid":
                continue
            d = stats.log_loss(S[c], S.y) - stats.log_loss(S["mid"], S.y)
            m, lo, hi = stats.cluster_bootstrap_mean(d, S.ticker, nb)
            r[f"ΔLL {name}−mid"] = m
            r[f"CI {name}"] = f"[{lo:+.4f}, {hi:+.4f}]"
            r[f"_lo {name}"], r[f"_hi {name}"] = lo, hi
        rows.append(r)
    return pd.DataFrame(rows).set_index("bucket")


def add_t_model(D, cfg, nus):
    """p_model_t: fair_yes with the Student-t CDF, nu from R8 (fitted on the first half of history) at the
    nearest R8 tau."""
    keys = np.array(sorted(nus))
    nu = np.array([nus[k] for k in keys])[np.abs(D.tau_s.to_numpy()[:, None] - keys[None, :]).argmin(axis=1)]
    kw = model_kwargs(cfg)
    kw.pop("cdf"), kw.pop("nu")
    p = np.full(len(D), np.nan)
    for v in np.unique(nu):
        s = nu == v
        S = D[s]
        p[s] = fair_yes(S.S.to_numpy(), S.strike.to_numpy(), S.t_ms.to_numpy(), S.close_ms.to_numpy(),
                        S.sigma_hat.to_numpy(), S.ssum.to_numpy(), S.n_obs.to_numpy(), cdf="t", nu=v, **kw)
    D["p_model_t"] = p
    return D


def _logit_table(D):
    out = []
    for b in ["all"] + bucket_labels():
        S = D if b == "all" else D[D.bucket == b]
        if len(S) < 500:
            continue
        X = np.column_stack([np.ones(len(S)), stats.logit(S.mid), stats.logit(S.p_model)])
        coef, se, _ = stats.logit_cluster(X, S.y.to_numpy(), S.ticker.to_numpy())
        out.append({"bucket": b, "rows": len(S), "c": coef[0], "a (mid)": coef[1], "SE a": se[1],
                    "b (model)": coef[2], "SE b": se[2], "t(b)": coef[2] / se[2]})
    return pd.DataFrame(out).set_index("bucket")


def _blend_oos(D, nb, model="p_model"):
    """Fit the R3 logit on the first half of the days, score log loss vs mid on the second half."""
    days = np.sort(D.date.unique())
    cut = days[len(days) // 2]
    tr, te = D[D.date < cut], D[D.date >= cut]

    def X(S):
        return np.column_stack([np.ones(len(S)), stats.logit(S.mid), stats.logit(S[model])])

    coef, _, _ = stats.logit_cluster(X(tr), tr.y.to_numpy(), tr.ticker.to_numpy())
    p = 1 / (1 + np.exp(-X(te) @ coef))
    d = stats.log_loss(p, te.y) - stats.log_loss(te.mid, te.y)
    m, lo, hi = stats.cluster_bootstrap_mean(d, te.ticker, nb)
    # same check for a recalibrated market alone (c + a logit(mid)) so any gain isn't just recalibration
    coef_m, _, _ = stats.logit_cluster(X(tr)[:, :2], tr.y.to_numpy(), tr.ticker.to_numpy())
    pm = 1 / (1 + np.exp(-X(te)[:, :2] @ coef_m))
    dm = stats.log_loss(pm, te.y) - stats.log_loss(te.mid, te.y)
    mm, lom, him = stats.cluster_bootstrap_mean(dm, te.ticker, nb)
    return {"fit_days": f"{days[0]} … {days[len(days) // 2 - 1]}", "test_days": f"{cut} … {days[-1]}",
            "coef": coef.tolist(), "test_rows": len(te), "test_markets": te.ticker.nunique(),
            "dLL": m, "lo": lo, "hi": hi, "dLL_recal_mid": mm, "lo_recal_mid": lom, "hi_recal_mid": him}


def run(cfg=None, log=print):
    cfg = cfg or load_config()
    nb = cfg.research.bootstrap_n
    plt = plt_setup()
    out = out_dir(cfg)

    H = quoted(hist_panel(cfg, log=log), cfg).copy()
    H = H[np.isfinite(H.p_model)]
    H["bucket"] = tau_bucket(H.tau_s)
    R = rec_panel(cfg, log=log)
    R = quoted(R[R.valid & np.isfinite(R.p_model)], cfg).copy()
    R["bucket"] = tau_bucket(R.tau_s)
    R["date"] = R.day
    R["micro"] = (R.bid * R.ask_qty + R.ask * R.bid_qty) / (R.bid_qty + R.ask_qty)

    sh = _scores(H, {"mid": "mid", "model": "p_model", "model, S at t-1s": "p_model_lag1"}, nb)
    sr = _scores(R, {"mid": "mid", "model": "p_model", "microprice": "micro"}, nb)
    r8 = read_summary(cfg, "r8")
    st = srt = None
    if r8:
        nus = {int(k): v for k, v in r8["nu_first_half"].items()}
        days = np.sort(H.date.unique())
        cut = days[len(days) // 2]
        H2 = add_t_model(H[H.date >= cut].copy(), cfg, nus)
        st = _scores(H2, {"mid": "mid", "model": "p_model", "model t-tails": "p_model_t"}, nb)
        R = add_t_model(R, cfg, nus)
        srt = _scores(R, {"mid": "mid", "model": "p_model", "model t-tails": "p_model_t"}, nb)
    lh, lr = _logit_table(H), _logit_table(R)
    oos_h, oos_r = _blend_oos(H, nb), _blend_oos(R, nb)
    oos_h_lag = _blend_oos(H, nb, "p_model_lag1")

    # reliability plot (history, all tau; recorded inset as second panel)
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.8))
    for ax, D, title in ((axes[0], H, f"History (candles), {len(H):,} rows"),
                         (axes[1], R, f"Recorded ticks (train days), {len(R):,} rows")):
        ax.plot([0, 1], [0, 1], color=GRID, lw=1, zorder=0)
        for c, lab, col, mk in (("mid", "market mid", BLUE, "o"), ("p_model", "model", ORANGE, "s")):
            rel = stats.reliability(D[c], D.y, bins=20)
            ax.plot(rel.p, rel.y, color=col, lw=2, marker=mk, ms=4, label=lab)
        ax.set_xlabel("forecast P(YES)")
        ax.set_ylabel("observed YES rate")
        ax.set_title(title)
        ax.grid(color=GRID, lw=0.6)
        ax.legend(frameon=False, loc="upper left")
    fig.tight_layout()
    fig.savefig(out / "r1_reliability.png", dpi=130)
    plt.close(fig)

    show_h = sh[[c for c in sh.columns if not c.startswith("_")]]
    show_r = sr[[c for c in sr.columns if not c.startswith("_")]]
    fm = {c: ".4f" for c in show_h.columns}
    L = ["## R1–R2: calibration of the market and the model", "",
         f"Outcome y = 1 if YES. Log loss clips probabilities to [{stats.P_EPS}, {1 - stats.P_EPS}]. "
         f"Rows need a two-sided quote with spread ≤ ${cfg.model.implied.max_spread}. "
         "ΔLL = mean log-loss difference vs the mid (**negative = better than the market**), with a 95 % "
         f"market-clustered bootstrap CI ({nb} resamples).", "",
         "![reliability](r1_reliability.png)", "",
         f"### History: {H.ticker.nunique():,} markets, {H.date.nunique()} days, 1-min candle quotes", ""]
    L += md_table(show_h, fm)
    L += ["", f"### Recorded ticks: {R.ticker.nunique()} usable markets on train days {sorted(R.day.unique())}, "
          "1 s sampling, book as of t", ""]
    L += md_table(show_r, fm)
    if st is not None:
        L += ["", f"### Fat-tailed model (R8): Student-t CDF, ν per τ fitted on history days before {cut}", "",
              f"History, days {cut} … {days[-1]} only (out of sample for ν):", ""]
        L += md_table(st[[c for c in st.columns if not c.startswith("_")]], fm)
        L += ["", "Recorded ticks (all after the ν fit):", ""]
        L += md_table(srt[[c for c in srt.columns if not c.startswith("_")]], fm)
    L += ["", "## R3: does the model add information to the market price?", "",
          "logit P(y) = c + a·logit(mid) + b·logit(p_model), market-clustered SEs. A significantly positive b "
          "means the model carries information the price lacks.", "", "History:", ""]
    L += md_table(lh, {"rows": ",.0f", "c": "+.3f", "a (mid)": ".3f", "SE a": ".3f", "b (model)": "+.3f", "SE b": ".3f",
                       "t(b)": "+.1f"})
    L += ["", "Recorded ticks:", ""]
    L += md_table(lr, {"rows": ",.0f", "c": "+.3f", "a (mid)": ".3f", "SE a": ".3f", "b (model)": "+.3f", "SE b": ".3f",
                       "t(b)": "+.1f"})
    L += ["", "Out of sample: the blend fitted on the first half of the days, scored on the second half "
          "(ΔLL vs mid, clustered CI). `recalibrated mid` is the same fit without the model term, so a gain "
          "of the blend beyond it is information from the model.", "",
          "| data | fit days | test days | test markets | ΔLL blend−mid | 95 % CI | ΔLL recalibrated mid−mid | 95 % CI |",
          "|---|---|---|---|---|---|---|---|"]
    for name, o in (("history", oos_h), ("history, model with S at t-1s", oos_h_lag), ("recorded", oos_r)):
        L.append(f"| {name} | {o['fit_days']} | {o['test_days']} | {o['test_markets']:,} | {o['dLL']:+.4f} | "
                 f"[{o['lo']:+.4f}, {o['hi']:+.4f}] | {o['dLL_recal_mid']:+.4f} | "
                 f"[{o['lo_recal_mid']:+.4f}, {o['hi_recal_mid']:+.4f}] |")
    summary = {
        "hist_t_all": None if st is None else {k: st.loc["all", k] for k in st.columns
                                               if not isinstance(st.loc["all", k], str)},
        "rec_t_all": None if srt is None else {k: srt.loc["all", k] for k in srt.columns
                                              if not isinstance(srt.loc["all", k], str)},
        "hist_all": {k: sh.loc["all", k] for k in sh.columns if not isinstance(sh.loc["all", k], str)},
        "rec_all": {k: sr.loc["all", k] for k in sr.columns if not isinstance(sr.loc["all", k], str)},
        "hist_b_t": float(lh.loc["all", "t(b)"]), "rec_b_t": float(lr.loc["all", "t(b)"]),
        "oos_hist": oos_h, "oos_hist_lag1": oos_h_lag, "oos_rec": oos_r,
    }
    write_section(cfg, "r1_r3", L, summary)
    log("[R1-R3] " + f"hist ΔLL model−mid {sh.loc['all', 'ΔLL model−mid']:+.4f} {sh.loc['all', 'CI model']}; "
        f"rec {sr.loc['all', 'ΔLL model−mid']:+.4f} {sr.loc['all', 'CI model']}; "
        f"b t-stat hist {lh.loc['all', 't(b)']:+.1f} rec {lr.loc['all', 't(b)']:+.1f}; "
        f"blend OOS hist {oos_h['dLL']:+.4f} [{oos_h['lo']:+.4f},{oos_h['hi']:+.4f}] "
        f"(S at t-1s {oos_h_lag['dLL']:+.4f} [{oos_h_lag['lo']:+.4f},{oos_h_lag['hi']:+.4f}]) "
        f"rec {oos_r['dLL']:+.4f} [{oos_r['lo']:+.4f},{oos_r['hi']:+.4f}]")
    return summary


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
