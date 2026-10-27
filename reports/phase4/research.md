# Phase 4: is there an edge?

Train data only. History: markets closing before **2026-08-08** (later days are the untouched holdout), 1-min candle quotes. Recorded ticks: train days ['2026-10-21', '2026-10-22', '2026-10-23', '2026-10-24']; holdout days ['2026-10-25', '2026-10-26'] not used. Every number below comes from the sections that follow; regenerate with `python -m kbt.research.run`.

## Go / no-go gate

| plan criterion | result | met |
|---|---|---|
| R2: model beats mid on log loss, 95 % CI excludes 0 | history ΔLL +0.0002 [-0.0006, +0.0011]; recorded +0.0042 [-0.0058, +0.0140]; fat-tailed model -0.0006 [-0.0016, +0.0004] | no |
| R3: model+market blend beats mid out of sample, CI excludes 0 | history -0.0009 [-0.0014, -0.0004]; with BRTI lagged 1 s -0.0008 [-0.0013, -0.0004] | **yes** |
| R7: ≥ 20 opportunities/day with fee-adjusted edge ≥ 1¢ and ≥ 50 contracts | recorded 1,384/day over the recorded share of each day (~4,878 per full day) | **yes** |
| **added check:** those opportunities paid (realized PnL CI above 0) | recorded -3.74¢/contract [-7.88, +0.58] | no |

**Formally the gate passes** (R3 and the R7 count). **In substance it does not:** the blend's gain is tiny (under 0.001 nats) and the opportunities the R7 count finds lose money on the tick data. The count is easy to meet because the model often disagrees with the price by more than fees, and the price is usually right. Proceeding to the v1 taker strategy as specified is not supported. See the recommendation at the end.

## Findings

1. **The market is efficient against this model.** Mid and model have the same log loss on 19,390 history markets (+0.0002); both are well calibrated (R1). The model term in R3 is significant (t = 9.0), but the out-of-sample blend gain is 0.0009 nats.
2. **No latency edge from BRTI** (R6). The book moves with the BRTI print, not after it: 86 % of a BRTI-driven fair move is in the mid when BRTI reaches Kalshi, 93 % after 400 ms, 99 % after 2 s. Market makers price off faster spot feeds.
3. **No average vol premium; the market's vol view drifted below ours** (R4, R9). Median σimp/σ̂ = 0.978 overall, but it fell from about 1.1 in January to about 0.9 by August.
4. **Fat tails are real and mostly priced** (R8, R5). |z| > 3 moves are ~7× more frequent than normal (t with ν ≈ 4.9 at 300 s); the t-CDF improves the model's log loss out of sample, yet it still only ties the mid. The market's smile is steeper than even the fat-tailed model beyond |z| ≈ 1.5.
5. **The model's edges mostly don't pay** (R7). On tick data the 1¢ signals lost 3.7¢/contract. On history they earned a little, but realized PnL is only 20–40 % of the predicted edge and most of it disappears when BRTI is lagged by 1 s.
6. **One candidate survived every history check:** buying the side the model favours when it is priced above 0.7 (BRTI lagged 1 s, θ = 1¢) earned about +1.3¢/contract, positive in 8 of 8 months (R9), while buying every such favourite loses after fees. All signals at θ = 3¢ decayed (4 of 8 months positive, negative since June). The favourite slice was found after looking at the data and is negative (wide CI) on the 4 recorded days, so it is a hypothesis, not a result.

## Recommendation

Do not build the v1 taker strategy as specified. Options, in the order I would take them:

1. **Keep recording, and pre-register the favourite hypothesis.** Testing a ~1.3¢ effect on binary payoffs (sd ≈ $0.40 per contract at p ≈ 0.8) to 2 SE needs ~3,800 independent opportunities, at least 40 full recorded days (more, because opportunities on one market share its outcome). Test it once on fresh tick data with latency, fees and size.
2. **Build the Phase 5 backtester anyway.** It is strategy-agnostic and is needed to test option 1 properly (latency, book walking, fees) and option 3.
3. **Maker quoting around fair value** (plan alternative). R6 shows the book reprices within ~0.5 s, so resting quotes get picked off unless they move faster; this needs queue modelling and is a larger project.
4. **Final-minute-only** (plan alternative): on recorded ticks the model scored better than the mid inside the settlement window (R2, bucket [0, 60) s), but on few rows with a CI covering 0, and the history candles have no quotes there. Worth a look once more tick data exists.

---

## R1–R2: calibration of the market and the model

Outcome y = 1 if YES. Log loss clips probabilities to [0.001, 0.999]. Rows need a two-sided quote with spread ≤ $0.04. ΔLL = mean log-loss difference vs the mid (**negative = better than the market**), with a 95 % market-clustered bootstrap CI (2000 resamples).

![reliability](r1_reliability.png)

### History: 19,390 markets, 206 days, 1-min candle quotes

| bucket | rows | markets | LL mid | Brier mid | LL model | Brier model | LL model, S at t-1s | Brier model, S at t-1s | ΔLL model−mid | CI model | ΔLL model, S at t-1s−mid | CI model, S at t-1s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| all | 267,649 | 19,390 | 0.4352 | 0.1450 | 0.4353 | 0.1451 | 0.4359 | 0.1453 | 0.0002 | [-0.0006, +0.0011] | 0.0008 | [-0.0001, +0.0017] |
| [60,180) | 37,996 | 19,315 | 0.1356 | 0.0399 | 0.1360 | 0.0401 | 0.1371 | 0.0404 | 0.0003 | [-0.0011, +0.0018] | 0.0015 | [-0.0000, +0.0030] |
| [180,450) | 95,622 | 19,354 | 0.3564 | 0.1132 | 0.3565 | 0.1132 | 0.3571 | 0.1134 | 0.0001 | [-0.0011, +0.0014] | 0.0007 | [-0.0005, +0.0020] |
| [450,900] | 134,031 | 19,365 | 0.5763 | 0.1976 | 0.5765 | 0.1976 | 0.5769 | 0.1978 | 0.0002 | [-0.0007, +0.0011] | 0.0006 | [-0.0003, +0.0015] |

### Recorded ticks: 109 usable markets on train days ['2026-10-21', '2026-10-22', '2026-10-23', '2026-10-24'], 1 s sampling, book as of t

| bucket | rows | markets | LL mid | Brier mid | LL model | Brier model | LL microprice | Brier microprice | ΔLL model−mid | CI model | ΔLL microprice−mid | CI microprice |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| all | 91,413 | 109 | 0.4646 | 0.1562 | 0.4687 | 0.1573 | 0.4645 | 0.1561 | 0.0042 | [-0.0058, +0.0140] | -0.0001 | [-0.0002, +0.0000] |
| [0,60) | 1,699 | 61 | 0.1797 | 0.0565 | 0.1431 | 0.0417 | 0.1803 | 0.0565 | -0.0366 | [-0.1092, +0.0100] | 0.0006 | [-0.0001, +0.0014] |
| [60,180) | 11,246 | 108 | 0.2340 | 0.0723 | 0.2349 | 0.0707 | 0.2340 | 0.0723 | 0.0009 | [-0.0233, +0.0288] | 0.0000 | [-0.0001, +0.0001] |
| [180,450) | 29,419 | 109 | 0.3907 | 0.1266 | 0.3944 | 0.1283 | 0.3906 | 0.1266 | 0.0037 | [-0.0079, +0.0160] | -0.0001 | [-0.0002, +0.0001] |
| [450,900] | 49,049 | 109 | 0.5716 | 0.1966 | 0.5782 | 0.1986 | 0.5715 | 0.1965 | 0.0066 | [-0.0045, +0.0202] | -0.0001 | [-0.0002, -0.0000] |

### Fat-tailed model (R8): Student-t CDF, ν per τ fitted on history days before 2026-04-27

History, days 2026-04-27 … 2026-08-07 only (out of sample for ν):

| bucket | rows | markets | LL mid | Brier mid | LL model | Brier model | LL model t-tails | Brier model t-tails | ΔLL model−mid | CI model | ΔLL model t-tails−mid | CI model t-tails |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| all | 135,473 | 9,709 | 0.4323 | 0.1438 | 0.4328 | 0.1439 | 0.4317 | 0.1436 | 0.0005 | [-0.0006, +0.0016] | -0.0006 | [-0.0016, +0.0004] |
| [60,180) | 19,355 | 9,692 | 0.1363 | 0.0402 | 0.1378 | 0.0405 | 0.1360 | 0.0402 | 0.0015 | [-0.0002, +0.0035] | -0.0003 | [-0.0018, +0.0013] |
| [180,450) | 48,322 | 9,697 | 0.3522 | 0.1114 | 0.3529 | 0.1115 | 0.3511 | 0.1112 | 0.0007 | [-0.0009, +0.0026] | -0.0010 | [-0.0024, +0.0004] |
| [450,900] | 67,796 | 9,705 | 0.5739 | 0.1964 | 0.5740 | 0.1965 | 0.5735 | 0.1963 | 0.0000 | [-0.0010, +0.0010] | -0.0005 | [-0.0016, +0.0007] |

Recorded ticks (all after the ν fit):

| bucket | rows | markets | LL mid | Brier mid | LL model | Brier model | LL model t-tails | Brier model t-tails | ΔLL model−mid | CI model | ΔLL model t-tails−mid | CI model t-tails |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| all | 91,413 | 109 | 0.4646 | 0.1562 | 0.4687 | 0.1573 | 0.4692 | 0.1573 | 0.0042 | [-0.0058, +0.0140] | 0.0046 | [-0.0089, +0.0189] |
| [0,60) | 1,699 | 61 | 0.1797 | 0.0565 | 0.1431 | 0.0417 | 0.1416 | 0.0405 | -0.0366 | [-0.1092, +0.0100] | -0.0381 | [-0.1120, +0.0115] |
| [60,180) | 11,246 | 108 | 0.2340 | 0.0723 | 0.2349 | 0.0707 | 0.2334 | 0.0702 | 0.0009 | [-0.0233, +0.0288] | -0.0006 | [-0.0250, +0.0263] |
| [180,450) | 29,419 | 109 | 0.3907 | 0.1266 | 0.3944 | 0.1283 | 0.3970 | 0.1290 | 0.0037 | [-0.0079, +0.0160] | 0.0064 | [-0.0116, +0.0262] |
| [450,900] | 49,049 | 109 | 0.5716 | 0.1966 | 0.5782 | 0.1986 | 0.5779 | 0.1982 | 0.0066 | [-0.0045, +0.0202] | 0.0063 | [-0.0084, +0.0246] |

## R3: does the model add information to the market price?

logit P(y) = c + a·logit(mid) + b·logit(p_model), market-clustered SEs. A significantly positive b means the model carries information the price lacks.

History:

| bucket | rows | c | a (mid) | SE a | b (model) | SE b | t(b) |
|---|---|---|---|---|---|---|---|
| all | 267,649 | +0.002 | 0.603 | 0.050 | +0.438 | 0.049 | +9.0 |
| [60,180) | 37,996 | -0.023 | 0.625 | 0.066 | +0.424 | 0.062 | +6.9 |
| [180,450) | 95,622 | +0.011 | 0.594 | 0.054 | +0.439 | 0.052 | +8.5 |
| [450,900] | 134,031 | -0.001 | 0.599 | 0.079 | +0.449 | 0.078 | +5.8 |

Recorded ticks:

| bucket | rows | c | a (mid) | SE a | b (model) | SE b | t(b) |
|---|---|---|---|---|---|---|---|
| all | 91,413 | -0.049 | 0.942 | 0.349 | +0.152 | 0.317 | +0.5 |
| [0,60) | 1,699 | +0.340 | -0.394 | 0.501 | +1.449 | 0.656 | +2.2 |
| [60,180) | 11,246 | +0.041 | 0.597 | 0.404 | +0.440 | 0.404 | +1.1 |
| [180,450) | 29,419 | -0.039 | 0.875 | 0.439 | +0.188 | 0.368 | +0.5 |
| [450,900] | 49,049 | -0.072 | 1.527 | 0.555 | -0.331 | 0.485 | -0.7 |

Out of sample: the blend fitted on the first half of the days, scored on the second half (ΔLL vs mid, clustered CI). `recalibrated mid` is the same fit without the model term, so a gain of the blend beyond it is information from the model.

| data | fit days | test days | test markets | ΔLL blend−mid | 95 % CI | ΔLL recalibrated mid−mid | 95 % CI |
|---|---|---|---|---|---|---|---|
| history | 2026-01-14 … 2026-04-26 | 2026-04-27 … 2026-08-07 | 9,709 | -0.0009 | [-0.0014, -0.0004] | -0.0001 | [-0.0005, +0.0003] |
| history, model with S at t-1s | 2026-01-14 … 2026-04-26 | 2026-04-27 … 2026-08-07 | 9,709 | -0.0008 | [-0.0013, -0.0004] | -0.0001 | [-0.0005, +0.0003] |
| recorded | 2026-10-21 … 2026-10-22 | 2026-10-23 … 2026-10-24 | 59 | +0.0420 | [-0.0097, +0.1044] | +0.0305 | [-0.0105, +0.0810] |


## R4: vol premium

σimp = vol at which the normal model reproduces the market mid (only where identified: p ∈ [0.03, 0.97], |Φ⁻¹(p)| ≥ 0.25, spread ≤ $0.04, sign agrees). σ̂ = Phase 3 forecast, σreal = √RV over the rest of the window. Ratios > 1 mean the market prices more vol.

![vol](r4_r5_vol.png)

**History overall** (163,318 checkpoints): median σimp/σ̂ **0.978** (IQR 0.866–1.109); median σimp/σreal 1.090 vs median σ̂/σreal 1.123 (medians against noisy realized vol are biased up for any forecast, so compare the two with each other). **Recorded ticks** (56,343 seconds): median σimp/σ̂ 0.974 (mid), 0.974 (microprice).

By τ (history):

| tau_s | n | markets | median σimp/σ̂ | IQR lo | IQR hi | median σimp/σreal | median σ̂/σreal |
|---|---|---|---|---|---|---|---|
| 840 | 7,716 | 7,716 | 0.9180 | 0.8121 | 1.0377 | 1.0166 | 1.1191 |
| 780 | 10,667 | 10,667 | 0.9505 | 0.8463 | 1.0674 | 1.0412 | 1.1082 |
| 720 | 12,292 | 12,292 | 0.9699 | 0.8664 | 1.0897 | 1.0642 | 1.1050 |
| 660 | 13,425 | 13,425 | 0.9829 | 0.8759 | 1.1020 | 1.0771 | 1.1049 |
| 600 | 13,974 | 13,974 | 0.9866 | 0.8803 | 1.1085 | 1.0825 | 1.1084 |
| 540 | 14,797 | 14,797 | 0.9919 | 0.8857 | 1.1154 | 1.0921 | 1.1108 |
| 480 | 15,227 | 15,227 | 0.9937 | 0.8849 | 1.1217 | 1.0964 | 1.1126 |
| 420 | 15,166 | 15,166 | 0.9994 | 0.8866 | 1.1318 | 1.1069 | 1.1158 |
| 360 | 14,692 | 14,692 | 0.9863 | 0.8754 | 1.1229 | 1.1047 | 1.1243 |
| 300 | 13,482 | 13,482 | 0.9799 | 0.8649 | 1.1169 | 1.1072 | 1.1355 |
| 240 | 11,975 | 11,975 | 0.9822 | 0.8638 | 1.1217 | 1.1203 | 1.1448 |
| 180 | 9,667 | 9,667 | 0.9636 | 0.8459 | 1.1098 | 1.1204 | 1.1662 |
| 120 | 7,088 | 7,088 | 0.9516 | 0.8287 | 1.1051 | 1.1357 | 1.2005 |
| 60 | 3,150 | 3,150 | 0.9992 | 0.8047 | 1.2298 | 1.2248 | 1.2433 |

By UTC time of day (history):

| hour_block | n | markets | median σimp/σ̂ | IQR lo | IQR hi | median σimp/σreal | median σ̂/σreal |
|---|---|---|---|---|---|---|---|
| 00-04 UTC | 27,850 | 3,275 | 0.9766 | 0.8690 | 1.1034 | 1.0932 | 1.1210 |
| 04-08 UTC | 26,202 | 3,125 | 1.0285 | 0.9088 | 1.1686 | 1.1459 | 1.1210 |
| 08-12 UTC | 26,366 | 3,134 | 0.9983 | 0.8861 | 1.1260 | 1.1065 | 1.1118 |
| 12-16 UTC | 27,572 | 3,280 | 0.9648 | 0.8578 | 1.0907 | 1.0343 | 1.0828 |
| 16-20 UTC | 27,897 | 3,281 | 0.9257 | 0.8300 | 1.0392 | 1.0658 | 1.1565 |
| 20-24 UTC | 27,431 | 3,275 | 0.9847 | 0.8651 | 1.1232 | 1.1171 | 1.1435 |

Weekday vs weekend (history):

| daytype | n | markets | median σimp/σ̂ | IQR lo | IQR hi | median σimp/σreal | median σ̂/σreal |
|---|---|---|---|---|---|---|---|
| weekday | 116,640 | 13,828 | 0.9727 | 0.8661 | 1.0994 | 1.0744 | 1.1117 |
| weekend | 46,678 | 5,542 | 0.9930 | 0.8667 | 1.1338 | 1.1414 | 1.1633 |

By τ bucket (recorded ticks):

| tb | n | markets | median σimp/σ̂ | IQR lo | IQR hi |
|---|---|---|---|---|---|
| [0, 60) | 450 | 25 | 0.8868 | 0.7311 | 1.0551 |
| [60, 180) | 4,983 | 75 | 0.9321 | 0.8026 | 1.1598 |
| [180, 450) | 20,748 | 106 | 0.9958 | 0.8862 | 1.1557 |
| [450, 900) | 30,162 | 109 | 0.9669 | 0.8724 | 1.1074 |

## R5: smile

Median σimp/σ̂ by |z| (history; recorded in the plot). **Selection matters here:** σimp is only identified for p ∈ [0.03, 0.97] and |Φ⁻¹(p)| ≥ 0.25, which caps σimp/σ̂ at small |z| and floors it at large |z|. The fair benchmark is therefore the fat-tailed model (R8 ν per τ) pushed through the same filters and the same normal inversion (`t-model` column): where the market's curve matches it, the market is simply pricing fat tails.

| zbin | n | markets | median σimp/σ̂ | IQR lo | IQR hi | t-model, same filters |
|---|---|---|---|---|---|---|
| (0.25, 0.5] | 40,907 | 16,063 | 0.9107 | 0.8159 | 1.0231 | 0.8483 |
| (0.5, 0.75] | 32,588 | 15,183 | 0.9505 | 0.8557 | 1.0670 | 0.8589 |
| (0.75, 1.0] | 24,430 | 13,416 | 0.9675 | 0.8779 | 1.0693 | 0.8738 |
| (1.0, 1.25] | 18,434 | 11,471 | 0.9922 | 0.9031 | 1.0938 | 0.8953 |
| (1.25, 1.5] | 13,955 | 9,458 | 1.0259 | 0.9369 | 1.1257 | 0.9241 |
| (1.5, 2.0] | 17,692 | 10,583 | 1.1046 | 1.0231 | 1.2022 | 0.9652 |
| (2.0, 2.5] | 6,318 | 4,607 | 1.2814 | 1.2027 | 1.3698 |  |
| (2.5, 3.0] | 1,462 | 1,253 | 1.5170 | 1.4459 | 1.6011 |  |

Quadratic correction curve: σimp/σ̂ ≈ 0.924 -0.037·|z| +0.085·|z|².
Unfiltered t-tails smile (ν=4.9, no selection): |z|=0.5: 0.824, |z|=1.0: 0.871, |z|=1.5: 0.937, |z|=2.0: 1.017, |z|=2.5: 1.103.


## R6: lead-lag between the book and BRTI

109 usable markets on recorded train days ['2026-10-21', '2026-10-22', '2026-10-23', '2026-10-24'], τ ∈ [61, 880] s, 200 ms grid, 434,112 usable steps. fair = fair_yes with σ fixed per market, so Δfair is BRTI only. BRTI reaches Kalshi 21 ms after its CF source time at the median (p90 52, p99 79 ms).

![lead-lag](r6_leadlag.png)

Peak cross-correlation: lag **0 ms** after CF source time (corr 0.396), **-200 ms** after arrival at Kalshi (corr 0.396). Correlation at lag 0 / +200 / +400 / +1000 ms (arrival time): 0.039 / 0.024 / 0.025 / 0.006.

Cumulative response of the mid to a BRTI-driven fair change (distributed-lag OLS, lags −2 s … +5 s; 1.0 = fully priced in):

| time after BRTI change | by CF source time | by arrival at Kalshi |
|---|---|---|
| 0 ms | 0.811 | 0.857 |
| 200 ms | 0.859 | 0.897 |
| 400 ms | 0.899 | 0.926 |
| 1000 ms | 0.957 | 0.962 |
| 2000 ms | 0.985 | 0.986 |
| 5000 ms | 0.994 | 0.992 |


## R7: can we trade it?

Taker orders of 50 contracts held to settlement, fees per `kbt/fees.py` (50 contracts at 50¢ pay 1.76¢ each). τ ∈ [20, 840] s, spread ≤ $0.04. An *opportunity* is a run of consecutive signals on one market and side; its PnL is taken at its first signal (market-clustered 95 % CI). Mean PnL is per contract in $.

### Recorded ticks (109 markets, 4 train days, 1 s, ≥ 50 contracts at the touch)

|  | signals/day | opportunities/day | opportunities | markets | mean edge | mean PnL | PnL CI |
|---|---|---|---|---|---|---|---|
| model · 1¢ | 7,672.5 | 1,384.5 | 5,538 | 109 | +0.0253 | -0.0374 | [-0.0788, +0.0058] |
| model · 2¢ | 4,846.5 | 908.2 | 3,633 | 109 | +0.0379 | -0.0397 | [-0.0900, +0.0124] |
| model · 3¢ | 3,208.8 | 608.2 | 2,433 | 108 | +0.0509 | -0.0303 | [-0.0867, +0.0252] |
| model t-tails · 1¢ | 7,797.0 | 1,185.5 | 4,742 | 109 | +0.0274 | -0.0336 | [-0.0740, +0.0053] |
| model t-tails · 2¢ | 5,437.2 | 802.0 | 3,208 | 108 | +0.0403 | -0.0332 | [-0.0894, +0.0231] |
| model t-tails · 3¢ | 3,991.5 | 593.8 | 2,375 | 105 | +0.0523 | -0.0352 | [-0.1055, +0.0383] |

Opportunities per day at θ = 1¢ (model): 2026-10-21: 1081, 2026-10-22: 1500, 2026-10-23: 1324, 2026-10-24: 1633. The recorded days cover only part of each day (109 usable of ~384 markets), so per-day counts are scaled to the share recorded in the gate below.

### History (19,390 markets, 1-min candle quotes, no sizes)

|  | signals/day | opportunities/day | opportunities | markets | mean edge | mean PnL | PnL CI |
|---|---|---|---|---|---|---|---|
| model · 1¢ | 407.4 | 209.0 | 43,044 | 18,556 | +0.0253 | +0.0047 | [+0.0007, +0.0090] |
| model · 2¢ | 240.7 | 138.5 | 28,531 | 15,595 | +0.0356 | +0.0096 | [+0.0047, +0.0150] |
| model · 3¢ | 140.0 | 88.2 | 18,176 | 11,603 | +0.0461 | +0.0126 | [+0.0059, +0.0192] |
| model, S at t-1s · 1¢ | 418.0 | 218.7 | 45,047 | 18,731 | +0.0269 | -0.0008 | [-0.0048, +0.0032] |
| model, S at t-1s · 2¢ | 251.4 | 148.5 | 30,588 | 16,122 | +0.0375 | +0.0020 | [-0.0029, +0.0070] |
| model, S at t-1s · 3¢ | 148.9 | 96.3 | 19,839 | 12,394 | +0.0486 | +0.0068 | [+0.0006, +0.0129] |
| model t-tails (days ≥ 2026-04-27) · 1¢ | 406.0 | 187.7 | 19,330 | 9,024 | +0.0252 | +0.0048 | [-0.0012, +0.0108] |
| model t-tails (days ≥ 2026-04-27) · 2¢ | 243.5 | 125.4 | 12,912 | 7,335 | +0.0359 | +0.0109 | [+0.0035, +0.0185] |
| model t-tails (days ≥ 2026-04-27) · 3¢ | 147.1 | 82.7 | 8,513 | 5,454 | +0.0464 | +0.0179 | [+0.0084, +0.0279] |

By the price paid for the contract bought (model-free check: buying *every* favourite priced 0.5–0.9 at τ ∈ {600, 300, 120} loses 0.9–2.1¢ after fees, so any gain below comes from the model's selection). **Caveat:** these slices were examined after seeing the totals (4 price buckets × thresholds × model variants), so a positive bucket is a hypothesis for fresh data, not a finding.

|  | opportunities | mean edge | mean PnL | PnL CI |
|---|---|---|---|---|
| history: model, θ 1¢ · (0.0, 0.3] | 14,280 | +0.0285 | -0.0063 | [-0.0134, +0.0006] |
| history: model, θ 1¢ · (0.3, 0.5] | 9,162 | +0.0242 | -0.0024 | [-0.0129, +0.0083] |
| history: model, θ 1¢ · (0.5, 0.7] | 4,964 | +0.0271 | +0.0220 | [+0.0083, +0.0355] |
| history: model, θ 1¢ · (0.7, 1.0] | 14,638 | +0.0224 | +0.0141 | [+0.0089, +0.0195] |
| history: model, S at t-1s, θ 1¢ · (0.0, 0.3] | 14,609 | +0.0307 | -0.0101 | [-0.0175, -0.0032] |
| history: model, S at t-1s, θ 1¢ · (0.3, 0.5] | 10,167 | +0.0271 | -0.0101 | [-0.0204, +0.0001] |
| history: model, S at t-1s, θ 1¢ · (0.5, 0.7] | 5,460 | +0.0286 | +0.0038 | [-0.0096, +0.0171] |
| history: model, S at t-1s, θ 1¢ · (0.7, 1.0] | 14,811 | +0.0226 | +0.0129 | [+0.0075, +0.0181] |
| history: model, S at t-1s, θ 3¢ · (0.0, 0.3] | 8,490 | +0.0504 | +0.0019 | [-0.0072, +0.0114] |
| history: model, S at t-1s, θ 3¢ · (0.3, 0.5] | 3,322 | +0.0522 | -0.0150 | [-0.0335, +0.0022] |
| history: model, S at t-1s, θ 3¢ · (0.5, 0.7] | 2,258 | +0.0512 | +0.0244 | [+0.0035, +0.0451] |
| history: model, S at t-1s, θ 3¢ · (0.7, 1.0] | 5,769 | +0.0427 | +0.0197 | [+0.0106, +0.0292] |
| recorded: model, θ 1¢ · (0.0, 0.3] | 1,882 | +0.0251 | -0.0140 | [-0.0739, +0.0547] |
| recorded: model, θ 1¢ · (0.3, 0.5] | 1,467 | +0.0239 | -0.0837 | [-0.1595, +0.0038] |
| recorded: model, θ 1¢ · (0.5, 0.7] | 720 | +0.0333 | -0.0217 | [-0.1365, +0.0854] |
| recorded: model, θ 1¢ · (0.7, 1.0] | 1,469 | +0.0231 | -0.0289 | [-0.1036, +0.0320] |

![edge](r7_edge.png)


## R8: tails of the standardized settlement move

z = (A − E_t[A]) / √Var_t[A] with the Phase 3 σ̂ and A recomputed from CF ticks. Under the model z ~ N(0, 1): std 1, excess kurtosis 0, P(|z|>2) = 0.0455, P(|z|>3) = 0.0027, P(|z|>4) = 0.00006. ν is the dof of a unit-variance Student-t fitted by maximum likelihood. ΔLL: log loss of fair_yes with that t CDF (ν fitted on days before 2026-04-27) minus the normal CDF, scored on days from 2026-04-27 (negative = t better; market-clustered CI).

| τ (s) | n | mean | std | excess kurt | P(|z|>2) | P(|z|>3) | P(|z|>4) | ν (all) | ν (first half) | ΔLL t−normal (2nd half) | CI |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 600 | 19,379 | -0.004 | 1.125 | 11.14 | 0.0652 | 0.0188 | 0.00707 | 5.7 | 5.8 | -0.0003 | [-0.0014, +0.0007] |
| 300 | 19,335 | -0.002 | 1.112 | 8.94 | 0.0656 | 0.0189 | 0.00626 | 4.9 | 4.9 | -0.0025 | [-0.0039, -0.0011] |
| 120 | 19,405 | -0.007 | 1.082 | 8.16 | 0.0600 | 0.0184 | 0.00675 | 4.6 | 4.5 | -0.0019 | [-0.0032, -0.0007] |
| 60 | 19,424 | +0.002 | 1.072 | 6.96 | 0.0607 | 0.0178 | 0.00587 | 4.5 | 4.6 | -0.0017 | [-0.0028, -0.0007] |
| 30 | 19,423 | -0.022 | 1.153 | 90.73 | 0.0643 | 0.0229 | 0.01014 | 3.5 | 3.5 | -0.0003 | [-0.0011, +0.0005] |

![tails](r8_tails.png)


## R9: stability

History only, 30 weeks. Log-loss difference model − mid per week: significantly negative (model better) in **3** weeks, significantly positive in **1**, CI covering 0 in the rest.

![stability](r9_stability.png)

By 4-hour UTC block:

| block | markets | ΔLL model−mid | lo | hi | median σimp/σ̂ |
|---|---|---|---|---|---|
| 00-04 UTC | 3,279 | +0.0008 | -0.0007 | +0.0024 | 0.977 |
| 04-08 UTC | 3,125 | -0.0016 | -0.0032 | +0.0002 | 1.028 |
| 08-12 UTC | 3,136 | -0.0013 | -0.0028 | +0.0003 | 0.998 |
| 12-16 UTC | 3,284 | +0.0019 | -0.0007 | +0.0056 | 0.965 |
| 16-20 UTC | 3,281 | +0.0007 | -0.0010 | +0.0023 | 0.926 |
| 20-24 UTC | 3,285 | +0.0003 | -0.0019 | +0.0025 | 0.985 |

R7 candidate **all signals, S at t-1s, θ 3¢**, by month (PnL per contract in $; 2 of 8 months with CI above 0):

| month | opportunities | mean PnL | lo | hi |
|---|---|---|---|---|
| 2026-01 | 2,180 | +0.0131 | -0.0065 | +0.0339 |
| 2026-02 | 2,383 | +0.0191 | +0.0025 | +0.0378 |
| 2026-03 | 2,143 | +0.0104 | -0.0087 | +0.0296 |
| 2026-04 | 2,564 | -0.0005 | -0.0168 | +0.0155 |
| 2026-05 | 3,177 | +0.0230 | +0.0067 | +0.0411 |
| 2026-06 | 3,282 | -0.0037 | -0.0197 | +0.0124 |
| 2026-07 | 3,245 | -0.0042 | -0.0189 | +0.0108 |
| 2026-08 | 865 | -0.0084 | -0.0375 | +0.0192 |

R7 candidate **favourites > 0.7, S at t-1s, θ 1¢**, by month (PnL per contract in $; 3 of 8 months with CI above 0):

| month | opportunities | mean PnL | lo | hi |
|---|---|---|---|---|
| 2026-01 | 1,821 | +0.0212 | +0.0043 | +0.0377 |
| 2026-02 | 2,651 | +0.0079 | -0.0053 | +0.0209 |
| 2026-03 | 2,083 | +0.0059 | -0.0099 | +0.0213 |
| 2026-04 | 2,016 | +0.0043 | -0.0105 | +0.0181 |
| 2026-05 | 2,557 | +0.0140 | +0.0010 | +0.0262 |
| 2026-06 | 1,574 | +0.0289 | +0.0165 | +0.0425 |
| 2026-07 | 1,768 | +0.0115 | -0.0046 | +0.0266 |
| 2026-08 | 341 | +0.0274 | -0.0037 | +0.0534 |

By week:

| week | markets | ΔLL model−mid | lo | hi | median σimp/σ̂ |
|---|---|---|---|---|---|
| 2026-01-12 | 472 | -0.0063 | -0.0120 | -0.0000 | 1.129 |
| 2026-01-19 | 664 | +0.0016 | -0.0035 | +0.0067 | 1.083 |
| 2026-01-26 | 664 | -0.0018 | -0.0064 | +0.0023 | 1.062 |
| 2026-02-02 | 664 | +0.0003 | -0.0048 | +0.0069 | 1.061 |
| 2026-02-09 | 664 | -0.0023 | -0.0055 | +0.0014 | 1.059 |
| 2026-02-16 | 664 | +0.0001 | -0.0041 | +0.0050 | 1.098 |
| 2026-02-23 | 654 | -0.0006 | -0.0041 | +0.0028 | 1.052 |
| 2026-03-02 | 643 | -0.0004 | -0.0036 | +0.0033 | 1.043 |
| 2026-03-09 | 646 | -0.0007 | -0.0040 | +0.0036 | 0.996 |
| 2026-03-16 | 660 | -0.0026 | -0.0048 | -0.0002 | 1.004 |
| 2026-03-23 | 659 | -0.0016 | -0.0044 | +0.0015 | 0.973 |
| 2026-03-30 | 660 | +0.0041 | +0.0009 | +0.0073 | 0.951 |
| 2026-04-06 | 660 | -0.0001 | -0.0027 | +0.0023 | 0.936 |
| 2026-04-13 | 650 | +0.0055 | -0.0030 | +0.0217 | 0.962 |
| 2026-04-20 | 657 | -0.0001 | -0.0031 | +0.0029 | 0.957 |
| 2026-04-27 | 660 | -0.0001 | -0.0035 | +0.0040 | 1.003 |
| 2026-05-04 | 658 | -0.0014 | -0.0044 | +0.0017 | 0.970 |
| 2026-05-11 | 658 | +0.0018 | -0.0022 | +0.0069 | 0.963 |
| 2026-05-18 | 660 | +0.0016 | -0.0024 | +0.0059 | 0.974 |
| 2026-05-25 | 660 | -0.0036 | -0.0073 | -0.0002 | 0.968 |
| 2026-06-01 | 658 | +0.0018 | -0.0019 | +0.0053 | 0.907 |
| 2026-06-08 | 658 | +0.0025 | -0.0005 | +0.0058 | 0.968 |
| 2026-06-15 | 659 | -0.0015 | -0.0054 | +0.0018 | 0.933 |
| 2026-06-22 | 661 | +0.0012 | -0.0023 | +0.0045 | 0.875 |
| 2026-06-29 | 663 | +0.0013 | -0.0033 | +0.0067 | 0.893 |
| 2026-07-06 | 663 | -0.0019 | -0.0057 | +0.0020 | 0.932 |
| 2026-07-13 | 663 | +0.0013 | -0.0020 | +0.0053 | 0.971 |
| 2026-07-20 | 661 | -0.0017 | -0.0047 | +0.0012 | 0.981 |
| 2026-07-27 | 657 | +0.0040 | -0.0008 | +0.0089 | 0.910 |
| 2026-08-03 | 470 | +0.0030 | -0.0013 | +0.0077 | 0.898 |

