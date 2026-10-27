"""R7: can we trade it? Fee-adjusted edge at the touch, size available, and whether it paid.

    python -m kbt.research.trading

Taker orders of C contracts (C = GATE_SIZE) held to settlement:
    buy YES at the ask:  edge = p_hat - ask - fee(C, ask)/C,        PnL/contract = y - ask - fee/C
    buy NO at the bid:   edge = bid - p_hat - fee(C, 1 - bid)/C,    PnL/contract = bid - y - fee/C
A signal at threshold theta needs edge > theta (and, on recorded ticks, at least C contracts at the
touch). Consecutive signals on the same market and side form one *opportunity* (episode); its
realized PnL is taken at its first signal so overlapping rows are not double counted.

Recorded ticks (1 s, sizes known) give the gate numbers. History (1-min candles, no sizes) shows
whether model-vs-market disagreements pay over 19k markets.
"""
import sys

import numpy as np
import pandas as pd

from kbt.config import load_config
from kbt.fees import taker_fee_per_contract
from kbt.research import stats
from kbt.research.calibration import add_t_model
from kbt.research.common import (BLUE, GRID, MUTED, ORANGE, md_table, out_dir, plt_setup, quoted, read_summary,
                                 write_section)
from kbt.research.panel import hist_panel, rec_panel

GATE_SIZE = 50
THETAS = (0.01, 0.02, 0.03)


def signals(D, pcol, theta, cfg, step, need_size):
    """One row per (row, side) with edge > theta; adds episode ids and realized PnL per contract."""
    out = []
    for side in ("yes", "no"):
        if side == "yes":
            px = D.ask.to_numpy()
            fee = taker_fee_per_contract(GATE_SIZE, px, cfg.fees)
            edge = D[pcol].to_numpy() - px - fee
            pnl = D.y.to_numpy() - px - fee
            size = D.ask_qty.to_numpy() if need_size else np.full(len(D), np.inf)
            price = px
        else:
            px = D.bid.to_numpy()
            fee = taker_fee_per_contract(GATE_SIZE, 1 - px, cfg.fees)
            edge = px - D[pcol].to_numpy() - fee
            pnl = px - D.y.to_numpy() - fee
            size = D.bid_qty.to_numpy() if need_size else np.full(len(D), np.inf)
            price = 1 - px
        sel = (edge > theta) & (size >= GATE_SIZE)
        if sel.any():
            S = D[sel][["ticker", "date", "t_ms", "tau_s", "z"]].copy()
            S["side"], S["edge"], S["pnl"], S["price"], S["size"] = side, edge[sel], pnl[sel], price[sel], size[sel]
            out.append(S)
    if not out:
        return pd.DataFrame(columns=["ticker", "date", "t_ms", "tau_s", "z", "side", "edge", "pnl", "price", "size",
                                     "episode"])
    S = pd.concat(out).sort_values(["ticker", "side", "t_ms"]).reset_index(drop=True)
    new = (S.ticker != S.ticker.shift()) | (S.side != S.side.shift()) | (S.t_ms.diff() > step)
    S["episode"] = new.cumsum()
    return S


def summarize(S, n_days, nb):
    if len(S) == 0:
        return {"signals/day": 0.0, "opportunities/day": 0.0, "mean edge": np.nan, "mean PnL": np.nan,
                "PnL CI": "", "_lo": np.nan, "_hi": np.nan, "opportunities": 0, "markets": 0}
    E = S.groupby("episode").first()
    m, lo, hi = stats.cluster_bootstrap_mean(E.pnl.to_numpy(), E.ticker.to_numpy(), nb)
    return {"signals/day": len(S) / n_days, "opportunities/day": len(E) / n_days, "opportunities": len(E),
            "markets": E.ticker.nunique(), "mean edge": E.edge.mean(), "mean PnL": m, "PnL CI": f"[{lo:+.4f}, {hi:+.4f}]",
            "_lo": lo, "_hi": hi}


def run(cfg=None, log=print):
    cfg = cfg or load_config()
    plt = plt_setup()
    out = out_dir(cfg)
    nb = cfg.research.bootstrap_n
    st = cfg.strategy
    r8 = read_summary(cfg, "r8")
    nus_half = {int(k): v for k, v in r8["nu_first_half"].items()} if r8 else None

    # ---- recorded ticks
    R = rec_panel(cfg, log=log)
    R = quoted(R[R.valid & (R.tau_s >= st.tau_min_s) & (R.tau_s <= st.tau_max_s)], cfg).copy()
    R["date"] = R.day
    if nus_half:
        R = add_t_model(R, cfg, nus_half)
    rec_days = R.date.nunique()
    models = [("model", "p_model")] + ([("model t-tails", "p_model_t")] if nus_half else [])
    rec_rows, rec_sig = [], {}
    for name, col in models:
        for th in THETAS:
            S = signals(R, col, th, cfg, cfg.research.rec_step_ms, need_size=True)
            rec_sig[(name, th)] = S
            rec_rows.append({"model": name, "θ": f"{th * 100:.0f}¢", **summarize(S, rec_days, nb)})
    RT = pd.DataFrame(rec_rows).set_index(["model", "θ"])
    per_day = (rec_sig[("model", 0.01)].groupby("episode").first().groupby("date").size()
               .reindex(sorted(R.date.unique()), fill_value=0))

    # ---- history
    H = hist_panel(cfg, log=log)
    H = quoted(H[(H.tau_s >= st.tau_min_s) & (H.tau_s <= st.tau_max_s) & np.isfinite(H.p_model)], cfg).copy()
    days = np.sort(H.date.unique())
    cut = days[len(days) // 2]
    hist_rows, hist_sig = [], {}
    variants = [("model", "p_model", H), ("model, S at t-1s", "p_model_lag1", H)]
    if nus_half:
        H2 = add_t_model(H[H.date >= cut].copy(), cfg, nus_half)
        variants.append((f"model t-tails (days ≥ {cut})", "p_model_t", H2))
    for name, col, D in variants:
        for th in THETAS:
            S = signals(D, col, th, cfg, 60_000, need_size=False)
            hist_sig[(name, th)] = S
            hist_rows.append({"model": name, "θ": f"{th * 100:.0f}¢", **summarize(S, D.date.nunique(), nb)})
    HT = pd.DataFrame(hist_rows).set_index(["model", "θ"])

    # where do signals come from, and do they pay? By the price paid for the contract bought.
    byp = []
    for src, key in (("history", ("model", 0.01)), ("history", ("model, S at t-1s", 0.01)),
                     ("history", ("model, S at t-1s", 0.03)), ("recorded", ("model", 0.01))):
        E1 = (hist_sig if src == "history" else rec_sig)[key].groupby("episode").first()
        E1["pb"] = pd.cut(E1.price, [0, 0.3, 0.5, 0.7, 1.0])
        for b, g in E1.groupby("pb", observed=True):
            m, lo, hi = stats.cluster_bootstrap_mean(g.pnl.to_numpy(), g.ticker.to_numpy(), nb)
            byp.append({"data": f"{src}: {key[0]}, θ {key[1] * 100:.0f}¢", "price paid": str(b),
                        "opportunities": len(g), "mean edge": g.edge.mean(), "mean PnL": m,
                        "PnL CI": f"[{lo:+.4f}, {hi:+.4f}]", "_lo": lo})
    BP = pd.DataFrame(byp).set_index(["data", "price paid"])

    # plot: predicted edge vs realized PnL by edge bucket (history, model)
    fig, ax = plt.subplots(figsize=(7.5, 4.6))
    for (name, col), c in zip((("model", "p_model"), ("model, S at t-1s", "p_model_lag1")), (BLUE, ORANGE)):
        S = signals(H, col, 0.0, cfg, 60_000, need_size=False).groupby("episode").first()
        S["eb"] = pd.cut(S.edge, [0, 0.01, 0.02, 0.03, 0.05, 0.08, 0.2])
        g = S.groupby("eb", observed=True)
        ax.plot(g.edge.mean(), g.pnl.mean(), color=c, lw=2, marker="o", ms=5, label=name)
    ax.plot([0, 0.12], [0, 0.12], color=MUTED, lw=1, ls="--", label="realized = predicted")
    ax.axhline(0, color=GRID, lw=1, zorder=0)
    ax.set_xlabel("predicted edge per contract after fees ($)")
    ax.set_ylabel("realized PnL per contract ($)")
    ax.set_title("R7: does the model's edge pay? (history, first signal per opportunity)")
    ax.grid(color=GRID, lw=0.6)
    ax.legend(frameon=False, fontsize=8)
    fig.tight_layout()
    fig.savefig(out / "r7_edge.png", dpi=130)
    plt.close(fig)

    show = lambda T: T[[c for c in T.columns if not c.startswith("_")]]
    f = {"signals/day": ",.1f", "opportunities/day": ",.1f", "opportunities": ",.0f", "markets": ",.0f",
         "mean edge": "+.4f", "mean PnL": "+.4f"}
    gate_opp = float(RT.loc[("model", "1¢"), "opportunities/day"])
    L = ["## R7: can we trade it?", "",
         f"Taker orders of {GATE_SIZE} contracts held to settlement, fees per `kbt/fees.py` "
         f"({GATE_SIZE} contracts at 50¢ pay {taker_fee_per_contract(GATE_SIZE, 0.5, cfg.fees) * 100:.2f}¢ each). "
         f"τ ∈ [{st.tau_min_s:g}, {st.tau_max_s:g}] s, spread ≤ ${cfg.model.implied.max_spread}. An *opportunity* is a "
         "run of consecutive signals on one market and side; its PnL is taken at its first signal "
         "(market-clustered 95 % CI). Mean PnL is per contract in $.", "",
         f"### Recorded ticks ({R.ticker.nunique()} markets, {rec_days} train days, 1 s, ≥ {GATE_SIZE} contracts at the "
         "touch)", ""]
    L += md_table(show(RT), f)
    L += ["", "Opportunities per day at θ = 1¢ (model): " + ", ".join(f"{d}: {n}" for d, n in per_day.items()) +
          f". The recorded days cover only part of each day ({R.ticker.nunique()} usable of "
          f"~{96 * rec_days} markets), so per-day counts are scaled to the share recorded in the gate below.", "",
          f"### History ({H.ticker.nunique():,} markets, 1-min candle quotes, no sizes)", ""]
    L += md_table(show(HT), f)
    L += ["", "By the price paid for the contract bought (model-free check: buying *every* favourite priced 0.5–0.9 "
          "at τ ∈ {600, 300, 120} loses 0.9–2.1¢ after fees, so any gain below comes from the model's selection). "
          "**Caveat:** these slices were examined after seeing the totals (4 price buckets × thresholds × model "
          "variants), so a positive bucket is a hypothesis for fresh data, not a finding.", ""]
    L += md_table(show(BP), f)
    L += ["", "![edge](r7_edge.png)"]
    coverage = R.ticker.nunique() / (96 * rec_days)
    summary = {"rec_opp_per_day_1c": gate_opp, "rec_coverage": coverage,
               "rec_opp_per_full_day_1c": gate_opp / coverage if coverage else np.nan,
               "rec_pnl_1c": [float(RT.loc[("model", "1¢"), "mean PnL"]), float(RT.loc[("model", "1¢"), "_lo"]),
                              float(RT.loc[("model", "1¢"), "_hi"])],
               "hist": {f"{m} {t}": [float(HT.loc[(m, t), "opportunities/day"]), float(HT.loc[(m, t), "mean edge"]),
                                     float(HT.loc[(m, t), "mean PnL"]), float(HT.loc[(m, t), "_lo"]),
                                     float(HT.loc[(m, t), "_hi"])] for m, t in HT.index},
               "rec": {f"{m} {t}": [float(RT.loc[(m, t), "opportunities/day"]), float(RT.loc[(m, t), "mean edge"]),
                                    float(RT.loc[(m, t), "mean PnL"]), float(RT.loc[(m, t), "_lo"]),
                                    float(RT.loc[(m, t), "_hi"])] for m, t in RT.index}}
    write_section(cfg, "r7", L, summary)
    log(f"[R7] recorded θ=1¢: {gate_opp:.1f} opp/day ({gate_opp / coverage:.0f} per full day), PnL "
        f"{RT.loc[('model', '1¢'), 'mean PnL']:+.4f} {RT.loc[('model', '1¢'), 'PnL CI']}; history θ=1¢: "
        f"{HT.loc[('model', '1¢'), 'opportunities/day']:.0f} opp/day PnL {HT.loc[('model', '1¢'), 'mean PnL']:+.4f} "
        f"{HT.loc[('model', '1¢'), 'PnL CI']}")
    return summary


def main(argv=None):
    sys.stdout.reconfigure(errors="replace")
    run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
