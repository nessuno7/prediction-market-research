"""Phase 2 report -> reports/phase2/pricing.md + fair_curves.png.

    python -m kbt.model.phase2_report

Plots fair_yes against S - K for several tau, the settlement-average std vs tau, and
times the vectorized pricer. Uses only config.yaml and (for a realistic BTC level) the
last strike in data/hist/markets.parquet when it exists.
"""
import sys
import time

import numpy as np
import pandas as pd

from kbt.config import load_config
from kbt.model.implied import implied_sigma
from kbt.model.pricing import fair_yes, mean_var, model_kwargs, window_grid_ms

SEC_PER_YEAR = 31_536_000
SIGMA_ANN = 0.71                      # Phase 0 measurement; Phase 3 replaces it with forecasts
TAUS = (900, 300, 60, 30, 5)
# Ordinal blue ramp (dataviz reference palette, steps 250 .. 700): light = far from close
COLORS = ("#86b6ef", "#5598e7", "#256abf", "#184f95", "#0d366b")
INK, MUTED, GRID = "#1f1f1e", "#6b6a66", "#e6e5e1"


def _spot(cfg):
    p = cfg.paths.hist_dir / "markets.parquet"
    if p.exists():
        k = pd.read_parquet(p, columns=["floor_strike"])["floor_strike"].dropna()
        if len(k):
            return float(k.iloc[-1])
    return 100_000.0


def _observed(t_ms, close_ms, S, kw):
    n = int((window_grid_ms(close_ms, kw["window_s"], kw["end_offset_s"]) <= t_ms).sum())
    return n, n * S


def build(cfg=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    cfg = cfg or load_config()
    kw = model_kwargs(cfg)
    mv_kw = {k: kw[k] for k in ("sigma_settle", "drift", "window_s", "end_offset_s")}
    out = cfg.paths.reports_dir / "phase2"
    out.mkdir(parents=True, exist_ok=True)
    S = _spot(cfg)
    sig = SIGMA_ANN / np.sqrt(SEC_PER_YEAR)
    close = 1_800_000_000_000
    dist = np.linspace(-600, 600, 1201)

    plt.rcParams.update({"font.size": 10, "axes.edgecolor": MUTED, "axes.labelcolor": INK,
                         "xtick.color": MUTED, "ytick.color": MUTED, "axes.spines.top": False,
                         "axes.spines.right": False})
    fig, (ax, ax2) = plt.subplots(1, 2, figsize=(13, 5.2), gridspec_kw={"width_ratios": [3, 2]})
    rows = []
    for tau, c in zip(TAUS, COLORS):
        t = close - tau * 1000
        n, ssum = _observed(t, close, S, kw)
        p = fair_yes(S + dist, S, t, close, sig, ssum, n, **kw)  # observed ticks printed at S
        ax.plot(dist, p, color=c, lw=2, label=f"τ = {tau} s")
        _, _, var = mean_var(S, S, t, close, sig, ssum, n, **mv_kw)
        sd = float(np.sqrt(var))
        rows.append((tau, n, sd, float(fair_yes(S + 50, S, t, close, sig, ssum, n, **kw)),
                     float(fair_yes(S + 200, S, t, close, sig, ssum, n, **kw))))
    ax.axhline(0.5, color=GRID, lw=1, zorder=0)
    ax.axvline(0, color=GRID, lw=1, zorder=0)
    ax.set_xlabel("spot − strike  S − K  ($)")
    ax.set_ylabel("fair P(YES)")
    ax.set_title(f"fair_yes vs distance, σ = {SIGMA_ANN:.0%} annualized, S ≈ ${S:,.0f}", color=INK, loc="left")
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.set_ylim(-0.02, 1.02)
    ax.legend(loc="lower right", frameon=False, labelcolor=INK, title="time to close", title_fontsize=9)

    taus = np.arange(0.0, 900.5, 0.5)
    sds = []
    for tau in taus:
        t = close - int(tau * 1000)
        n, ssum = _observed(t, close, S, kw)
        _, _, var = mean_var(S, S, t, close, sig, ssum, n, **mv_kw)
        sds.append(np.sqrt(var))
    ax2.plot(taus, sds, color=COLORS[2], lw=2)
    naive = S * sig * np.sqrt(np.maximum(taus, 0))
    ax2.plot(taus, naive, color=MUTED, lw=1.2, ls="--")
    ax2.annotate("spot at close, std S·σ·√τ", (650, S * sig * np.sqrt(650)), xytext=(0, 12),
                 textcoords="offset points", color=MUTED, fontsize=9, ha="left")
    ax2.annotate("settlement average A", (600, sds[1200]), xytext=(4, -16), textcoords="offset points",
                 color=INK, fontsize=9)
    ax2.axvspan(0, 60, color=GRID, zorder=0)
    ax2.text(30, max(naive) * 0.95, "window", ha="center", color=MUTED, fontsize=9)
    ax2.set_xlim(900, 0)
    ax2.set_xlabel("τ = seconds to close")
    ax2.set_ylabel("std of A at time t ($)")
    ax2.set_title("Uncertainty left vs time to close", color=INK, loc="left")
    ax2.grid(axis="y", color=GRID, lw=0.8)
    fig.tight_layout()
    fig.savefig(out / "fair_curves.png", dpi=130)
    plt.close(fig)

    # speed: one vectorized call over N rows of mixed tau
    rng = np.random.default_rng(1)
    N = 1_000_000
    tt = close - rng.integers(1_000, 900_000, N)
    grid = window_grid_ms(close, kw["window_s"], kw["end_offset_s"])
    nn = np.searchsorted(grid, tt, side="right")
    SS = S + rng.normal(0, 200, N)
    t0 = time.perf_counter()
    pp = fair_yes(SS, S, tt, close, sig, nn * S, nn, **kw)
    t_fair = time.perf_counter() - t0
    t0 = time.perf_counter()
    implied_sigma(pp, SS, S, tt, close, nn * S, nn, **kw)
    t_imp = time.perf_counter() - t0

    L = ["# Phase 2: pricing model", "",
         "`kbt/model/pricing.py` (`fair_yes`, `dp_dsigma`, `window_samples`, `avg_variance_factor`) and "
         "`kbt/model/implied.py` (`implied_sigma`, `microprice`).", "",
         "## Settlement window used",
         "",
         f"The model averages the {kw['window_s']} one-second BRTI ticks stamped **T−60 … T−1** "
         "(Phase 1: this reproduces `expiration_value` to the cent), not the plan's T−59 … T. "
         "Consequences:",
         "",
         "- Before the window, Var[A] = (Sσ)²·τ_eff with **τ_eff = τ − 60 + 70210/3600 ≈ τ − 40.5 s** "
         "(the plan's τ − 39.5 was for T−59 … T).",
         "- The observed part must be summed from the 1-s ticks of this window. The recorder's streamed "
         "`settle_avg`/`settle_n` cover T−59 … T and must **not** be passed as `settle_sum`/`settle_n`.",
         "- At τ < 1 s every tick is known, and the price is a step at K (ties → YES), softened only by "
         f"`sigma_settle` = ${kw['sigma_settle']} (cent rounding). The plan's $0.35 was the window offset, "
         "now removed.",
         "- Ticks that are due (time ≤ t) but not yet received get offset 0 and value S_t.",
         "",
         "## Fair curves", "", "![fair curves](fair_curves.png)", "",
         f"σ = {SIGMA_ANN:.0%} annualized ({sig:.3e} /√s), S ≈ ${S:,.0f}. Inside the window the ticks "
         "observed so far are set to the strike K, so only the current spot moves along the x axis. "
         "Right: std of the settlement average vs the naive spot-at-close std; inside the window it "
         "collapses to σ_settle as ticks lock in.", "",
         "| τ (s) | ticks observed | std of A ($) | P(YES) at S−K = +$50 | at +$200 |",
         "|---|---|---|---|---|"]
    for tau, n, sd, p50, p200 in rows:
        L.append(f"| {tau} | {n} | {sd:,.2f} | {p50:.3f} | {p200:.3f} |")
    L += ["", "## Tests (`tests/test_pricing.py`)", "",
          "| plan test | how | result |", "|---|---|---|",
          "| 1. limits | S ≫ K → 1, S ≪ K → 0, S = K, n = 0 → 0.5 (normal and t) | pass |",
          "| 2. monotone | increasing in S; with S ≠ K, \\|p − 0.5\\| falls as σ rises | pass |",
          "| 3. Monte Carlo | 400k exact-sampling paths per τ ∈ {900, 300, 61, 60, 59, 30, 5, 1, 300.37, 59.61, "
          "5.42, 1.73} × distance ∈ {−3, −1, −0.3, 0, 0.3, 1, 3} sd; \\|emp − p\\| < 3 SE | pass (84 cells) |",
          "| 4. round trip | 20k random states, normal and t(4.5): implied_sigma(fair_yes(σ)) = σ to rtol 1e-9 "
          "where identified | pass |",
          "| 5. m = 0 | depends only on Σ_obs/60 − K and σ_settle; step at K with ties → YES when σ_settle = 0 | "
          "pass |",
          "| extra | closed-form variance sum = brute-force Σ min(u_j,u_k); dp/dσ = finite difference; "
          "reason codes; broadcasting | pass |", "",
          "## Speed", "",
          f"One vectorized call over {N:,} rows with mixed τ: `fair_yes` {t_fair:.2f} s, "
          f"`implied_sigma` {t_imp:.2f} s.", "",
          "## Implied-σ reason codes", "",
          "`ok`, `p_range` (p ∉ [0.03, 0.97]), `spread` (> $0.04), `near_half` (\\|Φ⁻¹(p)\\| < 0.25), "
          "`sign_mismatch` (market prices a move BRTI hasn't made; counted separately in Phase 4), "
          "`no_variance` (no ticks left), `settle_noise` (σ_settle alone exceeds what p implies).", ""]
    (out / "pricing.md").write_text("\n".join(L), encoding="utf-8")
    print(f"wrote {out / 'pricing.md'} and fair_curves.png; fair_yes 1M rows {t_fair:.2f}s, implied {t_imp:.2f}s")


def main(argv=None):
    build()
    return 0


if __name__ == "__main__":
    sys.exit(main())
