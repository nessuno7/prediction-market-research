# Final report: Kalshi 15-minute Bitcoin markets (KXBTC15M)

Branch `bitcoin-15-min-markets` (same code as `master`), research from 2026-10 to 2026-10-27. Closed after
Phase 4: **no tradable edge.** The detailed reports are in `reports/phase1` to `reports/phase4`; this page
sums them up.

## Verdict

Kalshi's 15-minute BTC markets are priced as well as our best model prices them:
- **Calibration:** across 19,390 past markets, the market's mid price and a careful fair-value model (BRTI
  spot, the official 60-second settlement average, forecast volatility and fat tails) predict results equally
  well.
- **Latency:** the book reprices with the BRTI print, not after it.
- **Trading:** the model's apparent opportunities lose money on real tick data: **−3.7¢ per contract**.

Building the planned taker strategy was not supported.

## Phase 1: data (`reports/phase1/summary.md`)

- **Live recorder** (`record_live.py`): Kalshi order books, trades and the 5 Hz BRTI feed, 6 days
  (Oct 21–26). Usable: 136 of 422 markets, because the PC was off or asleep about half of each day.
- **Order book rebuilt from the deltas:** it matches Kalshi's own best bid/ask in **99.93 %** of 145,257
  checks.
- **Settlement rule confirmed:** the mean of the 1-second CF ticks from T−60 to T−1, rounded half up.
  It reproduces the official value in **165 of 165** recorded markets and almost all of 27,065 past ones.
- **History:** 29,911 settled markets (Dec 2025 – Oct 2026), 446,265 one-minute candles, and the past BRTI
  at 1 s and 200 ms (about 83 million ticks).
- **Clock and latency** measured (`reports/phase1/latency.md`). The PC clock drifts about 0.15 s an hour.

## Phase 2: pricing model (`reports/phase2/pricing.md`)

- **Model:** `fair_yes` gives the exact probability that the settlement average ends above the strike,
  including the part of the averaging window already observed. `implied_sigma` inverts it.
- **Checks:** Monte Carlo on 84 cells, round trips, limits and monotonicity all pass.
- **Speed:** 1 million prices in 0.18 s.

## Phase 3: volatility forecasting (`reports/phase3/vol_forecast.md`)

- **Tested:** 16 forecasters on 77,546 checkpoints over 206 days, scored with QLIKE on the realized
  variance that matters for settlement.
- **Default: log-HAR with weekday/weekend seasonality**, the best one that doesn't read market prices.
- **The market's implied vol barely helps:** blending it in improves QLIKE by only 0.0006.

## Phase 4: is there an edge? (`reports/phase4/research.md`)

| Question | Answer |
|---|---|
| Does the model beat the market's price? (R1–R2) | No. Same log loss on 19,390 markets (Δ +0.0002, CI [−0.0006, +0.0011]); both well calibrated |
| Does the model add information? (R3) | Statistically yes (t = 9), economically no: 0.0009 nats out of sample |
| Does the book lag BRTI? (R6) | No. 86 % of a BRTI move is already in the mid when BRTI reaches Kalshi, 99 % after 2 s |
| Is volatility mispriced? (R4, R9) | No average premium (σimp/σ̂ = 0.98), but it drifted from about 1.1 in January to about 0.9 by August |
| Fat tails? (R8, R5) | Real (\|z\| > 3 about 7× more often than normal; t with ν ≈ 4.9) and mostly priced, with a steep smile |
| Can it be traded? (R7) | No. On tick data the 1¢ signals lost **3.7¢ per contract**. History showed small gains, but they mostly vanish when BRTI is lagged 1 s |
| Stable? (R9) | Model vs market: no consistent winner, week to week or by time of day |

**The go/no-go gate passed formally but not in substance.** It counted opportunities, and the model often
disagrees with the price by more than fees. But the price was usually right, so those opportunities lost
money.

**One hypothesis was left untested:** buying the side the model favours when it is priced above 0.70 (BRTI
lagged 1 s, 1¢ threshold) made about +1.3¢ per contract, positive in all 8 months of history. But it was
found after looking at the data and was negative on the 4 recorded days. Testing it properly needs at least
40 full recorded days, and it was never run.

## What happened next

- **The Phase 5 backtester was planned but not built** (`kbt/backtest/` is an empty package).
- **The project moved to cross-venue arbitrage** on Polymarket and Limitless (branch
  `market-open-arbitrage`, see its `reports/xvenue/FINAL_REPORT.md`). It reached the same conclusion:
  the crypto markets are efficient at every speed reachable from a home PC.

## Lessons

1. **Professional market makers price these contracts off faster spot feeds.** Fair-value models tie the
   market at best.
2. **"Opportunities" counted against a model are mostly the model's own errors.** Always check realized
   P&L, not just the count.
3. **A latency edge needs to be under about 0.5 s,** which a home setup can't reach.
