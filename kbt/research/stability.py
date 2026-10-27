"""R9: stability of R2 (model vs mid log loss), R4 (sigma_imp / sigma_hat) and the R7 candidates over time.

    python -m kbt.research.stability

History only (the recorded days are too few to split). Per ISO week and per 4-hour UTC block:
mean log-loss difference model - mid with a market-clustered CI, and median sigma_imp / sigma_hat.
Per month: realized PnL of the two R7 candidates that survived the 1-s BRTI lag (all signals at
theta = 3c, and model-selected contracts priced above 0.7 at theta = 1c).
"""
import sys

import numpy as np
import pandas as pd

from kbt.config import load_config
from kbt.research import stats
from kbt.research.common import BLUE, GRID, MUTED, ORANGE, md_table, out_dir, plt_setup, quoted, write_section
from kbt.research.panel import hist_panel
from kbt.research.trading import signals


def _ll_by(D, key, nb):
    rows = []
    for k, g in D.groupby(key):
        d = stats.log_loss(g.p_model, g.y) - stats.log_loss(g.mid, g.y)
        m, lo, hi = stats.cluster_bootstrap_mean(d, g.ticker, nb)
        r = g.sigma_imp / g.sigma_hat
        rows.append({key: k, "markets": g.ticker.nunique(), "ΔLL model−mid": m, "lo": lo, "hi": hi,
                     "median σimp/σ̂": np.nanmedian(r)})
    return pd.DataFrame(rows).set_index(key)


def _pnl_by_month(E, nb):
    rows = []
    for mth, g in E.groupby("month"):
        m, lo, hi = stats.cluster_bootstrap_mean(g.pnl.to_numpy(), g.ticker.to_numpy(), nb)
        rows.append({"month": mth, "opportunities": len(g), "mean PnL": m, "lo": lo, "hi": hi})
    return pd.DataFrame(rows).set_index("month")


def run(cfg=None, log=print):
    cfg = cfg or load_config()
    plt = plt_setup()
    out = out_dir(cfg)
    nb = min(cfg.research.bootstrap_n, 1000)
    H = quoted(hist_panel(cfg, log=log), cfg).copy()
    H = H[np.isfinite(H.p_model)]
    ts = pd.to_datetime(H.t_s, unit="s")
    H["week"] = ts.dt.to_period("W-SUN").dt.start_time.dt.strftime("%Y-%m-%d")
    H["block"] = (ts.dt.hour // 4 * 4).map(lambda h: f"{h:02d}-{h + 4:02d} UTC")
    W = _ll_by(H, "week", nb)
    B = _ll_by(H, "block", nb)

    st = cfg.strategy
    T = H[(H.tau_s >= st.tau_min_s) & (H.tau_s <= st.tau_max_s)]
    cands = {}
    for name, col, th, pmin in (("all signals, S at t-1s, θ 3¢", "p_model_lag1", 0.03, 0.0),
                                ("favourites > 0.7, S at t-1s, θ 1¢", "p_model_lag1", 0.01, 0.7)):
        E = signals(T, col, th, cfg, 60_000, need_size=False).groupby("episode").first()
        E = E[E.price > pmin].copy()
        E["month"] = pd.to_datetime(E.t_ms, unit="ms").dt.strftime("%Y-%m")
        cands[name] = _pnl_by_month(E, nb)

    fig, axes = plt.subplots(1, 3, figsize=(15, 4.4))
    x = pd.to_datetime(W.index)
    ax = axes[0]
    ax.errorbar(x, W["ΔLL model−mid"], yerr=[W["ΔLL model−mid"] - W.lo, W.hi - W["ΔLL model−mid"]],
                fmt="o", color=BLUE, ms=4, lw=1, capsize=0)
    ax.axhline(0, color=MUTED, lw=1, ls="--")
    ax.set_title("R9: log loss model − mid, by week")
    ax.set_ylabel("ΔLL (negative = model better)")
    ax = axes[1]
    ax.plot(x, W["median σimp/σ̂"], color=BLUE, lw=2, marker="o", ms=3)
    ax.axhline(1, color=MUTED, lw=1, ls="--")
    ax.set_title("R9: median σimp / σ̂, by week")
    ax = axes[2]
    for (name, P), c in zip(cands.items(), (BLUE, ORANGE)):
        xm = pd.to_datetime(P.index)
        ax.errorbar(xm, P["mean PnL"] * 100, yerr=[(P["mean PnL"] - P.lo) * 100, (P.hi - P["mean PnL"]) * 100],
                    fmt="o-", color=c, ms=4, lw=1.5, capsize=0, label=name)
    ax.axhline(0, color=MUTED, lw=1, ls="--")
    ax.set_title("R9: R7 candidates, PnL by month")
    ax.set_ylabel("¢ per contract")
    ax.legend(frameon=False, fontsize=8)
    for a in axes:
        a.grid(axis="y", color=GRID, lw=0.6)
        a.tick_params(axis="x", labelrotation=30)
    fig.tight_layout()
    fig.savefig(out / "r9_stability.png", dpi=130)
    plt.close(fig)

    pos_w = int((W.lo > 0).sum())
    neg_w = int((W.hi < 0).sum())
    L = ["## R9: stability", "",
         f"History only, {len(W)} weeks. Log-loss difference model − mid per week: significantly negative (model "
         f"better) in **{neg_w}** weeks, significantly positive in **{pos_w}**, CI covering 0 in the rest.", "",
         "![stability](r9_stability.png)", "", "By 4-hour UTC block:", ""]
    L += md_table(B, {"markets": ",.0f", "ΔLL model−mid": "+.4f", "lo": "+.4f", "hi": "+.4f", "median σimp/σ̂": ".3f"})
    for name, P in cands.items():
        n_pos = int((P.lo > 0).sum())
        L += ["", f"R7 candidate **{name}**, by month (PnL per contract in $; {n_pos} of {len(P)} months with CI "
              "above 0):", ""]
        L += md_table(P, {"opportunities": ",.0f", "mean PnL": "+.4f", "lo": "+.4f", "hi": "+.4f"})
    L += ["", "By week:", ""]
    L += md_table(W, {"markets": ",.0f", "ΔLL model−mid": "+.4f", "lo": "+.4f", "hi": "+.4f", "median σimp/σ̂": ".3f"})
    summary = {"weeks": len(W), "weeks_model_better": neg_w, "weeks_model_worse": pos_w,
               "candidates": {n: {"months": len(P), "months_ci_above_0": int((P.lo > 0).sum()),
                                  "months_mean_above_0": int((P["mean PnL"] > 0).sum())} for n, P in cands.items()}}
    write_section(cfg, "r9", L, summary)
    log(f"[R9] weeks model better {neg_w}, worse {pos_w} of {len(W)}; " + "; ".join(
        f"{n}: {s['months_mean_above_0']}/{s['months']} months > 0" for n, s in summary["candidates"].items()))
    return summary


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
