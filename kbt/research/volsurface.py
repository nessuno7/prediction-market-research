"""R4 vol premium and R5 smile.

    python -m kbt.research.volsurface

R4  sigma_imp / sigma_hat and sigma_imp / sigma_realized by tau, UTC time of day, weekday/weekend and
    |z|. sigma_imp is the normal-model implied vol of the market mid (history: 1-min candle at t;
    recorded: book mid at t, also the microprice); sigma_realized = sqrt of the Phase 3 weighted
    realized variance over the rest of the window. Ratios of noisy quantities are summarized by
    the median of the ratio and by the ratio of mean variances.
R5  sigma_imp / sigma_hat against |z| (distance to strike in model sds). If the true move is a
    unit-variance Student-t (R8) and the market prices it, a normal-implied vol rises with |z|:
    ratio(|z|) = |z| / |Phi^-1(T_nu(|z| k))|. That curve is drawn for comparison, and a
    quadratic in |z| is fitted to the bin medians as the correction curve.
"""
import sys

import numpy as np
import pandas as pd
from scipy import stats as sps

from kbt.config import load_config
from kbt.model.implied import OK, implied_sigma
from kbt.model.pricing import model_kwargs
from kbt.research.common import (AQUA, BLUE, GRID, MUTED, ORANGE, md_table, out_dir, plt_setup, quoted,
                                 read_summary, write_section)
from kbt.research.calibration import add_t_model
from kbt.research.panel import hist_panel, rec_panel

SEC_PER_YEAR = 31_536_000
Z_BINS = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0]


def _summ(g):
    r = g.ratio_f
    out = {"n": len(g), "markets": g.ticker.nunique(), "median σimp/σ̂": r.median(), "IQR lo": r.quantile(0.25),
           "IQR hi": r.quantile(0.75)}
    if "rv" in g:
        # both medians vs noisy realized vol are biased up the same way; compare them with each other
        out["median σimp/σreal"] = (g.sigma_imp / np.sqrt(g.rv)).median()
        out["median σ̂/σreal"] = (g.sigma_hat / np.sqrt(g.rv)).median()
    return pd.Series(out)


def t_smile(absz, nu):
    k = np.sqrt(nu / (nu - 2))
    p = sps.t.cdf(absz * k, nu)
    return absz / sps.norm.ppf(p)


def rec_implied(R, cfg):
    kw = model_kwargs(cfg)
    im = cfg.model.implied
    out = {}
    for name, p in (("mid", (R.bid + R.ask) / 2),
                    ("micro", (R.bid * R.ask_qty + R.ask * R.bid_qty) / (R.bid_qty + R.ask_qty))):
        s, why = implied_sigma(p.to_numpy(), R.S.to_numpy(), R.strike.to_numpy(), R.t_ms.to_numpy(),
                               R.close_ms.to_numpy(), R.ssum.to_numpy(), R.n_obs.to_numpy(),
                               spread=(R.ask - R.bid).to_numpy(), min_abs_z=im.min_abs_z, p_min=im.p_min,
                               p_max=im.p_max, max_spread=im.max_spread, **kw)
        out[name] = np.where(why == OK, s, np.nan)
    return out


def run(cfg=None, log=print):
    cfg = cfg or load_config()
    plt = plt_setup()
    out = out_dir(cfg)
    H = hist_panel(cfg, log=log)
    r8 = read_summary(cfg, "r8")
    if r8:   # the fat-tailed model's probabilities pushed through the same filters and normal inversion
        Q = quoted(H[np.isfinite(H.sigma_hat) & np.isfinite(H.S)], cfg).copy()
        Q = add_t_model(Q, cfg, {int(k): v for k, v in r8["nu_all"].items()})
        kw = model_kwargs(cfg)
        im = cfg.model.implied
        st, why = implied_sigma(Q.p_model_t.to_numpy(), Q.S.to_numpy(), Q.strike.to_numpy(), Q.t_ms.to_numpy(),
                                Q.close_ms.to_numpy(), Q.ssum.to_numpy(), Q.n_obs.to_numpy(), spread=Q.spread.to_numpy(),
                                min_abs_z=im.min_abs_z, p_min=im.p_min, p_max=im.p_max, max_spread=im.max_spread, **kw)
        Q = Q[why == OK].assign(ratio_f=st[why == OK] / Q.sigma_hat.to_numpy()[why == OK],
                                sigma_imp=st[why == OK])
        tq = Q.groupby(pd.cut(Q.z.abs(), Z_BINS), observed=True).ratio_f.median()
    H = H[np.isfinite(H.sigma_imp) & np.isfinite(H.sigma_hat)].copy()
    H["ratio_f"] = H.sigma_imp / H.sigma_hat
    H["hour_block"] = (H.t_s % 86400 // 3600 // 4 * 4).map(lambda h: f"{h:02d}-{h + 4:02d} UTC")
    H["daytype"] = np.where(pd.to_datetime(H.t_s, unit="s").dt.dayofweek >= 5, "weekend", "weekday")
    H["absz"] = H.z.abs()
    H["zbin"] = pd.cut(H.absz, Z_BINS)

    R = rec_panel(cfg, log=log)
    R = quoted(R[R.valid], cfg).copy()
    imp = rec_implied(R, cfg)
    R["sigma_imp"], R["sigma_imp_micro"] = imp["mid"], imp["micro"]
    R = R[np.isfinite(R.sigma_imp)].copy()
    R["ratio_f"] = R.sigma_imp / R.sigma_hat
    R["absz"] = R.z.abs()
    R["zbin"] = pd.cut(R.absz, Z_BINS)

    by_tau = H.groupby("tau_s").apply(_summ, include_groups=False).sort_index(ascending=False)
    by_hour = H.groupby("hour_block").apply(_summ, include_groups=False)
    by_day = H.groupby("daytype").apply(_summ, include_groups=False)
    by_z = H.groupby("zbin", observed=True).apply(_summ, include_groups=False)
    all_h = _summ(H)
    rec_tau = R.assign(tb=pd.cut(R.tau_s, [0, 60, 180, 450, 900], right=False)).groupby("tb", observed=True)[
        ["ratio_f", "ticker"]].apply(_summ)
    rec_z = R.groupby("zbin", observed=True)[["ratio_f", "ticker"]].apply(_summ)
    all_r = _summ(R)
    micro_ratio = np.nanmedian(R.sigma_imp_micro / R.sigma_hat)

    # R5 correction curve: quadratic in |z| through the bin medians (weights = counts)
    mids = np.array([iv.mid for iv in by_z.index])
    coef = np.polyfit(mids, by_z["median σimp/σ̂"].to_numpy(), 2, w=np.sqrt(by_z["n"].to_numpy()))

    fig, axes = plt.subplots(1, 3, figsize=(15, 4.4))
    ax = axes[0]
    ax.plot(by_tau.index, by_tau["median σimp/σ̂"], color=BLUE, lw=2, marker="o", ms=4, label="σimp / σ̂ (median)")
    ax.fill_between(by_tau.index, by_tau["IQR lo"], by_tau["IQR hi"], color=BLUE, alpha=0.12, lw=0)
    ax.plot(by_tau.index, by_tau["median σimp/σreal"], color=ORANGE, lw=2, marker="s", ms=4,
            label="σimp / σreal (median)")
    ax.plot(by_tau.index, by_tau["median σ̂/σreal"], color=MUTED, lw=1.2, ls="--", label="σ̂ / σreal (median)")
    ax.axhline(1, color=GRID, lw=1, zorder=0)
    ax.set_xlim(870, 30)
    ax.set_xlabel("τ (s)")
    ax.set_ylabel("vol ratio")
    ax.set_title("R4: implied vs forecast and realized, by τ")
    ax.legend(frameon=False, fontsize=8)
    ax.grid(axis="y", color=GRID, lw=0.6)
    ax = axes[1]
    hb = by_hour
    ax.bar(np.arange(len(hb)), hb["median σimp/σ̂"], color=BLUE, width=0.6)
    ax.set_xticks(np.arange(len(hb)))
    ax.set_xticklabels(hb.index, fontsize=8)
    ax.axhline(1, color=MUTED, lw=1, ls="--")
    ax.set_ylim(0.8, max(1.2, hb["median σimp/σ̂"].max() * 1.05))
    ax.set_ylabel("median σimp / σ̂")
    ax.set_title("R4: by UTC time of day")
    ax.grid(axis="y", color=GRID, lw=0.6)
    ax = axes[2]
    zz = np.linspace(0.25, 3, 100)
    ax.plot(mids, by_z["median σimp/σ̂"], color=BLUE, lw=2, marker="o", ms=4, label="history (candles)")
    ax.plot([iv.mid for iv in rec_z.index], rec_z["median σimp/σ̂"], color=AQUA, lw=2, marker="^", ms=4,
            label="recorded ticks")
    ax.plot(zz, np.polyval(coef, zz), color=BLUE, lw=1, ls=":", label="quadratic fit")
    if r8:
        ax.plot([iv.mid for iv in tq.index], tq.values, color=ORANGE, lw=1.5, marker="s", ms=4,
                label="t-tails model, same filters")
    ax.axhline(1, color=GRID, lw=1, zorder=0)
    ax.set_xlabel("|z| = |E[A] − K| / model sd")
    ax.set_ylabel("median σimp / σ̂")
    ax.set_title("R5: smile")
    ax.legend(frameon=False, fontsize=8)
    ax.grid(axis="y", color=GRID, lw=0.6)
    fig.tight_layout()
    fig.savefig(out / "r4_r5_vol.png", dpi=130)
    plt.close(fig)

    f = {"n": ",.0f", "markets": ",.0f"}
    L = ["## R4: vol premium", "",
         "σimp = vol at which the normal model reproduces the market mid (only where identified: "
         "p ∈ [0.03, 0.97], |Φ⁻¹(p)| ≥ 0.25, spread ≤ $0.04, sign agrees). σ̂ = Phase 3 forecast, σreal = √RV over "
         "the rest of the window. Ratios > 1 mean the market prices more vol.", "",
         "![vol](r4_r5_vol.png)", "",
         f"**History overall** ({int(all_h['n']):,} checkpoints): median σimp/σ̂ **{all_h['median σimp/σ̂']:.3f}** "
         f"(IQR {all_h['IQR lo']:.3f}–{all_h['IQR hi']:.3f}); median σimp/σreal {all_h['median σimp/σreal']:.3f} "
         f"vs median σ̂/σreal {all_h['median σ̂/σreal']:.3f} (medians against noisy realized vol are biased up "
         "for any forecast, so compare the two with each other). "
         f"**Recorded ticks** ({int(all_r['n']):,} seconds): median σimp/σ̂ {all_r['median σimp/σ̂']:.3f} (mid), "
         f"{micro_ratio:.3f} (microprice).", "",
         "By τ (history):", ""]
    L += md_table(by_tau, f)
    L += ["", "By UTC time of day (history):", ""]
    L += md_table(by_hour, f)
    L += ["", "Weekday vs weekend (history):", ""]
    L += md_table(by_day, f)
    L += ["", "By τ bucket (recorded ticks):", ""]
    L += md_table(rec_tau[["n", "markets", "median σimp/σ̂", "IQR lo", "IQR hi"]], f)
    L += ["", "## R5: smile", "",
          "Median σimp/σ̂ by |z| (history; recorded in the plot). **Selection matters here:** σimp is only "
          "identified for p ∈ [0.03, 0.97] and |Φ⁻¹(p)| ≥ 0.25, which caps σimp/σ̂ at small |z| and floors it at "
          "large |z|. The fair benchmark is therefore the fat-tailed model (R8 ν per τ) pushed through the same "
          "filters and the same normal inversion (`t-model` column): where the market's curve matches it, the "
          "market is simply pricing fat tails.", ""]
    bz = by_z[["n", "markets", "median σimp/σ̂", "IQR lo", "IQR hi"]].copy()
    if r8:
        bz["t-model, same filters"] = tq.reindex(bz.index).to_numpy()
    L += md_table(bz, f)
    L += ["", f"Quadratic correction curve: σimp/σ̂ ≈ {coef[2]:.3f} {coef[1]:+.3f}·|z| {coef[0]:+.3f}·|z|²."]
    nu300 = r8["nu_all"]["300"] if r8 else None
    if nu300:
        tz = {b: t_smile(np.array([b]), nu300)[0] for b in (0.5, 1.0, 1.5, 2.0, 2.5)}
        L += [f"Unfiltered t-tails smile (ν={nu300:.1f}, no selection): "
              + ", ".join(f"|z|={b}: {v:.3f}" for b, v in tz.items()) + "."]
    summary = {"hist_median_ratio": float(all_h["median σimp/σ̂"]), "rec_median_ratio": float(all_r["median σimp/σ̂"]),
               "hist_median_imp_real": float(all_h["median σimp/σreal"]),
               "hist_median_hat_real": float(all_h["median σ̂/σreal"]),
               "smile_coef": coef.tolist(), "by_tau_median": by_tau["median σimp/σ̂"].to_dict()}
    write_section(cfg, "r4_r5", L, summary)
    log(f"[R4-R5] hist median σimp/σ̂ {all_h['median σimp/σ̂']:.3f}, rec {all_r['median σimp/σ̂']:.3f}; "
        f"median vs realized: imp {all_h['median σimp/σreal']:.3f} hat {all_h['median σ̂/σreal']:.3f}")
    return summary


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
