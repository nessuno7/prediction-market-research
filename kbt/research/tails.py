"""R8: tails of the standardized settlement move (plan §3.4).

    python -m kbt.research.tails

At each history checkpoint tau, z = (A - E_t[A]) / sqrt(Var_t[A]) with the Phase 3 sigma_hat, where
A is the settlement average recomputed from CF ticks. If the model is right, z ~ N(0, 1).
Per tau: moments, tail frequencies, and nu of a unit-variance Student-t fitted by maximum
likelihood. Then out of sample (fit nu on the first half of the days, score the second half):
log loss of fair_yes with the normal vs the fitted t CDF against the actual outcome.
"""
import sys

import numpy as np
import pandas as pd
from scipy import optimize, stats as sps

from kbt.config import load_config
from kbt.model.pricing import fair_yes, mean_var, model_kwargs
from kbt.research import stats
from kbt.research.common import BLUE, GRID, MUTED, ORANGE, md_table, out_dir, plt_setup, write_section
from kbt.research.panel import hist_panel

TAUS = (600, 300, 120, 60, 30)


def unit_t_nll(nu, z):
    k = np.sqrt(nu / (nu - 2))
    return -np.sum(sps.t.logpdf(z * k, nu) + np.log(k))


def fit_nu(z):
    z = z[np.isfinite(z)]
    res = optimize.minimize_scalar(lambda lnu: unit_t_nll(2 + np.exp(lnu), z), bounds=(-4, 6), method="bounded")
    return 2 + np.exp(res.x)


def standardized(D, cfg):
    kw = model_kwargs(cfg)
    diff, _, var = mean_var(D.S.to_numpy(), D.strike.to_numpy(), D.t_ms.to_numpy(), D.close_ms.to_numpy(),
                            D.sigma_hat.to_numpy(), D.ssum.to_numpy(), D.n_obs.to_numpy(),
                            **{k: kw[k] for k in ("sigma_settle", "drift", "window_s", "end_offset_s")})
    ea = diff + D.strike.to_numpy()
    return (D.A_cf.to_numpy() - ea) / np.sqrt(var)


def run(cfg=None, log=print):
    cfg = cfg or load_config()
    plt = plt_setup()
    out = out_dir(cfg)
    nb = cfg.research.bootstrap_n
    H = hist_panel(cfg, log=log)
    H = H[H.tau_s.isin(TAUS) & np.isfinite(H.A_cf) & np.isfinite(H.sigma_hat)].copy()
    H["zr"] = standardized(H, cfg)
    H = H[np.isfinite(H.zr)]
    days = np.sort(H.date.unique())
    cut = days[len(days) // 2]

    rows, nus = [], {}
    kw = model_kwargs(cfg)
    for tau in TAUS:
        D = H[H.tau_s == tau]
        z = D.zr.to_numpy()
        nu_all = fit_nu(z)
        nu_tr = fit_nu(z[(D.date < cut).to_numpy()])
        nus[tau] = nu_tr
        te = D[D.date >= cut]
        args = (te.S.to_numpy(), te.strike.to_numpy(), te.t_ms.to_numpy(), te.close_ms.to_numpy(),
                te.sigma_hat.to_numpy(), te.ssum.to_numpy(), te.n_obs.to_numpy())
        base = {k: kw[k] for k in ("sigma_settle", "drift", "window_s", "end_offset_s")}
        p_n = fair_yes(*args, cdf="normal", **base)
        p_t = fair_yes(*args, cdf="t", nu=nu_tr, **base)
        d = stats.log_loss(p_t, te.y) - stats.log_loss(p_n, te.y)
        m, lo, hi = stats.cluster_bootstrap_mean(d, te.ticker, nb)
        rows.append({"τ (s)": tau, "n": len(z), "mean": z.mean(), "std": z.std(), "excess kurt": sps.kurtosis(z),
                     "P(|z|>2)": np.mean(np.abs(z) > 2), "P(|z|>3)": np.mean(np.abs(z) > 3),
                     "P(|z|>4)": np.mean(np.abs(z) > 4), "ν (all)": nu_all, "ν (first half)": nu_tr,
                     "ΔLL t−normal (2nd half)": m, "CI": f"[{lo:+.4f}, {hi:+.4f}]", "_lo": lo, "_hi": hi})
    T = pd.DataFrame(rows).set_index("τ (s)")

    # tail exceedance plot
    fig, axes = plt.subplots(1, len(TAUS), figsize=(14, 3.6), sharey=True)
    x = np.linspace(0, 6, 121)
    for ax, tau in zip(axes, TAUS):
        z = np.abs(H.loc[H.tau_s == tau, "zr"].to_numpy())
        emp = [(z > v).mean() for v in x]
        nu = T.loc[tau, "ν (all)"]
        k = np.sqrt(nu / (nu - 2))
        ax.semilogy(x, emp, color=BLUE, lw=2, label="realized")
        ax.semilogy(x, 2 * sps.norm.sf(x), color=MUTED, lw=1.2, ls="--", label="normal")
        ax.semilogy(x, 2 * sps.t.sf(x * k, nu), color=ORANGE, lw=1.5, label=f"t, ν={nu:.1f}")
        ax.set_title(f"τ = {tau} s")
        ax.set_xlabel("|z|")
        ax.set_ylim(1e-5, 1.2)
        ax.grid(color=GRID, lw=0.6)
        ax.legend(frameon=False, fontsize=8, loc="lower left")
    axes[0].set_ylabel("P(|z| > x)")
    fig.tight_layout()
    fig.savefig(out / "r8_tails.png", dpi=130)
    plt.close(fig)

    show = T[[c for c in T.columns if not c.startswith("_")]]
    L = ["## R8: tails of the standardized settlement move", "",
         "z = (A − E_t[A]) / √Var_t[A] with the Phase 3 σ̂ and A recomputed from CF ticks. Under the model "
         "z ~ N(0, 1): std 1, excess kurtosis 0, P(|z|>2) = 0.0455, P(|z|>3) = 0.0027, P(|z|>4) = 0.00006. "
         f"ν is the dof of a unit-variance Student-t fitted by maximum likelihood. ΔLL: log loss of fair_yes "
         f"with that t CDF (ν fitted on days before {cut}) minus the normal CDF, scored on days from {cut} "
         "(negative = t better; market-clustered CI).", ""]
    L += md_table(show, {"n": ",.0f", "mean": "+.3f", "std": ".3f", "excess kurt": ".2f", "P(|z|>2)": ".4f",
                         "P(|z|>3)": ".4f", "P(|z|>4)": ".5f", "ν (all)": ".1f", "ν (first half)": ".1f",
                         "ΔLL t−normal (2nd half)": "+.4f"})
    L += ["", "![tails](r8_tails.png)"]
    summary = {"nu_first_half": {int(k): float(v) for k, v in nus.items()},
               "nu_all": {int(k): float(T.loc[k, "ν (all)"]) for k in TAUS},
               "std": {int(k): float(T.loc[k, "std"]) for k in TAUS},
               "dLL_t_minus_normal": {int(k): [float(T.loc[k, "ΔLL t−normal (2nd half)"]), float(T.loc[k, "_lo"]),
                                               float(T.loc[k, "_hi"])] for k in TAUS}}
    write_section(cfg, "r8", L, summary)
    log("[R8] " + "; ".join(f"τ={k}: std {T.loc[k, 'std']:.3f} ν {T.loc[k, 'ν (all)']:.1f} ΔLL "
                            f"{T.loc[k, 'ΔLL t−normal (2nd half)']:+.4f} {T.loc[k, 'CI']}" for k in TAUS))
    return summary


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
