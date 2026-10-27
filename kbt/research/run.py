"""Phase 4: run every research script and assemble reports/phase4/research.md with the go/no-go gate.

    python -m kbt.research.run              # run all, then assemble
    python -m kbt.research.run --assemble   # only re-assemble from the existing sections

Order matters: R8 (tails) feeds R2's fat-tailed model, R5's benchmark and R7.
"""
import argparse
import sys

from kbt.config import load_config
from kbt.research import calibration, leadlag, stability, tails, trading, volsurface
from kbt.research.common import out_dir, read_summary
from kbt.research.panel import recorded_split

STEPS = [("r8", tails), ("r1_r3", calibration), ("r4_r5", volsurface), ("r6", leadlag), ("r7", trading),
         ("r9", stability)]
ORDER = ["r1_r3", "r4_r5", "r6", "r7", "r8", "r9"]
GATE_OPP = 20


def gate(cfg):
    c, r7 = read_summary(cfg, "r1_r3"), read_summary(cfg, "r7")
    h, r = c["hist_all"], c["rec_all"]
    r2_hist = h["_hi model"] < 0
    r2_rec = r["_hi model"] < 0
    o = c["oos_hist"]
    r3_hist = o["hi"] < 0
    r3_hist_lag = c["oos_hist_lag1"]["hi"] < 0
    cond1 = r2_hist or r2_rec or r3_hist
    opp = r7["rec_opp_per_day_1c"]
    cond2 = opp >= GATE_OPP
    pnl, lo, hi = r7["rec_pnl_1c"]
    paid = lo > 0
    return {"r2_hist": r2_hist, "r2_rec": r2_rec, "r3_hist": r3_hist, "r3_hist_lag": r3_hist_lag, "cond1": cond1,
            "opp": opp, "cond2": cond2, "pnl": (pnl, lo, hi), "paid": paid, "formal": cond1 and cond2}


def assemble(cfg, log=print):
    out = out_dir(cfg)
    g = gate(cfg)
    c, r45, r6, r7, r8, r9 = (read_summary(cfg, k) for k in ("r1_r3", "r4_r5", "r6", "r7", "r8", "r9"))
    train, hold = recorded_split(cfg)
    yn = lambda b: "**yes**" if b else "no"
    h, o, ol = c["hist_all"], c["oos_hist"], c["oos_hist_lag1"]
    ht = c.get("hist_t_all") or {}
    fav = r9["candidates"]["favourites > 0.7, S at t-1s, θ 1¢"]
    all3 = r9["candidates"]["all signals, S at t-1s, θ 3¢"]
    L = ["# Phase 4: is there an edge?", "",
         f"Train data only. History: markets closing before **{cfg.research.holdout_start}** (later days are the "
         f"untouched holdout), 1-min candle quotes. Recorded ticks: train days {train}; holdout days {hold} not "
         "used. Every number below comes from the sections that follow; regenerate with "
         "`python -m kbt.research.run`.", "",
         "## Go / no-go gate", "",
         "| plan criterion | result | met |", "|---|---|---|",
         f"| R2: model beats mid on log loss, 95 % CI excludes 0 | history ΔLL {h['ΔLL model−mid']:+.4f} "
         f"[{h['_lo model']:+.4f}, {h['_hi model']:+.4f}]; recorded {c['rec_all']['ΔLL model−mid']:+.4f} "
         f"[{c['rec_all']['_lo model']:+.4f}, {c['rec_all']['_hi model']:+.4f}]"
         + (f"; fat-tailed model {ht['ΔLL model t-tails−mid']:+.4f} [{ht['_lo model t-tails']:+.4f}, "
            f"{ht['_hi model t-tails']:+.4f}]" if ht else "") + f" | {yn(g['r2_hist'] or g['r2_rec'])} |",
         f"| R3: model+market blend beats mid out of sample, CI excludes 0 | history {o['dLL']:+.4f} "
         f"[{o['lo']:+.4f}, {o['hi']:+.4f}]; with BRTI lagged 1 s {ol['dLL']:+.4f} [{ol['lo']:+.4f}, {ol['hi']:+.4f}] "
         f"| {yn(g['r3_hist'])} |",
         f"| R7: ≥ {GATE_OPP} opportunities/day with fee-adjusted edge ≥ 1¢ and ≥ 50 contracts | recorded "
         f"{g['opp']:,.0f}/day over the recorded share of each day (~{r7['rec_opp_per_full_day_1c']:,.0f} per full "
         f"day) | {yn(g['cond2'])} |",
         f"| **added check:** those opportunities paid (realized PnL CI above 0) | recorded "
         f"{g['pnl'][0] * 100:+.2f}¢/contract [{g['pnl'][1] * 100:+.2f}, {g['pnl'][2] * 100:+.2f}] | {yn(g['paid'])} |",
         "",
         f"**Formally the gate {'passes' if g['formal'] else 'fails'}** (R3 and the R7 count). **In substance it "
         "does not:** the blend's gain is tiny (under 0.001 nats) and the opportunities the R7 count finds lose "
         "money on the tick data. The count is easy to meet because the model often disagrees with the "
         "price by more than fees, and the price is usually right. Proceeding to the v1 taker strategy as specified "
         "is not supported. See the recommendation at the end.", "",
         "## Findings", "",
         f"1. **The market is efficient against this model.** Mid and model have the same log loss on "
         f"{h['markets']:,} history markets ({h['ΔLL model−mid']:+.4f}); both are well calibrated (R1). The model "
         f"term in R3 is significant (t = {c['hist_b_t']:.1f}), but the out-of-sample blend gain is "
         f"{abs(o['dLL']):.4f} nats.",
         f"2. **No latency edge from BRTI** (R6). The book moves with the BRTI print, not after it: "
         f"{r6['cum_rcv']['0'] * 100:.0f} % of a BRTI-driven fair move is in the mid when BRTI reaches Kalshi, "
         f"{r6['cum_rcv']['400'] * 100:.0f} % after 400 ms, {r6['cum_rcv']['2000'] * 100:.0f} % after 2 s. Market makers "
         "price off faster spot feeds.",
         f"3. **No average vol premium; the market's vol view drifted below ours** (R4, R9). Median σimp/σ̂ = "
         f"{r45['hist_median_ratio']:.3f} overall, but it fell from about 1.1 in January to about 0.9 by August.",
         "4. **Fat tails are real and mostly priced** (R8, R5). |z| > 3 moves are ~7× more frequent than normal "
         f"(t with ν ≈ {r8['nu_all']['300']:.1f} at 300 s); the t-CDF improves the model's log loss out of sample, "
         "yet it still only ties the mid. The market's smile is steeper than even the fat-tailed model beyond "
         "|z| ≈ 1.5.",
         f"5. **The model's edges mostly don't pay** (R7). On tick data the 1¢ signals lost "
         f"{abs(g['pnl'][0]) * 100:.1f}¢/contract. On history they earned a little, but realized PnL is only "
         "20–40 % of the predicted edge and most of it disappears when BRTI is lagged by 1 s.",
         f"6. **One candidate survived every history check:** buying the side the model favours when it is priced "
         f"above 0.7 (BRTI lagged 1 s, θ = 1¢) earned about +1.3¢/contract, positive in {fav['months_mean_above_0']} "
         f"of {fav['months']} months (R9), while buying every such favourite loses after fees. All signals at θ = 3¢ "
         f"decayed ({all3['months_mean_above_0']} of {all3['months']} months positive, negative since June). The "
         "favourite slice was found after looking at the data and is negative (wide CI) on the 4 recorded days, so "
         "it is a hypothesis, not a result.", "",
         "## Recommendation", "",
         "Do not build the v1 taker strategy as specified. Options, in the order I would take them:", "",
         "1. **Keep recording, and pre-register the favourite hypothesis.** Testing a ~1.3¢ effect on binary "
         "payoffs (sd ≈ $0.40 per contract at p ≈ 0.8) to 2 SE needs ~3,800 independent opportunities, at least 40 "
         "full recorded days (more, because opportunities on one market share its outcome). Test it once on fresh tick data with latency, fees and size.",
         "2. **Build the Phase 5 backtester anyway.** It is strategy-agnostic and is needed to test option 1 "
         "properly (latency, book walking, fees) and option 3.",
         "3. **Maker quoting around fair value** (plan alternative). R6 shows the book reprices within ~0.5 s, so "
         "resting quotes get picked off unless they move faster; this needs queue modelling and is a larger "
         "project.",
         "4. **Final-minute-only** (plan alternative): on recorded ticks the model scored better than the mid "
         "inside the settlement window (R2, bucket [0, 60) s), but on few rows with a CI covering 0, and the "
         "history candles have no quotes there. Worth a look once more tick data exists.", "",
         "---", ""]
    for k in ORDER:
        L.append((out / "sections" / f"{k}.md").read_text(encoding="utf-8"))
        L.append("")
    (out / "research.md").write_text("\n".join(L), encoding="utf-8")
    log(f"[phase4] gate formal={'PASS' if g['formal'] else 'FAIL'}, opportunities paid={g['paid']}; "
        f"wrote {out / 'research.md'}")
    return g


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--assemble", action="store_true", help="only re-assemble research.md")
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")
    cfg = load_config()
    if not a.assemble:
        for key, mod in STEPS:
            mod.run(cfg)
    assemble(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
