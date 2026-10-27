# Phase 3: volatility forecasting

History 2025-12-10 … day before **2026-08-08** (holdout untouched). 19,443 markets × τ ∈ [600, 300, 120, 60] s = **77,546 checkpoints** on 206 scored days (first 30 days are warm-up only). Rows where any forecaster is undefined are dropped so every forecaster is scored on the same set.

**Target:** realized variance of 1-s BRTI log returns over the market's remaining window, weighted like Var[A] in the Phase 2 model (weights = share of settlement ticks still ahead of each return; Σw² equals the pricing variance factor exactly). **Loss:** QLIKE = RV/v̂ − ln(RV/v̂) − 1, lower is better. Fitted forecasters (HAR, blend) are refit daily on all earlier days.

## Out-of-sample QLIKE by checkpoint

| forecaster | τ=600 | τ=300 | τ=120 | τ=60 | all |
|---|---|---|---|---|---|
| `blend(HAR+season_wk, implied)` (market) | 0.1994 | 0.2269 | 0.3315 | 0.4773 | 0.3089 |
| **`HAR+season_wk`** | 0.2007 | 0.2270 | 0.3324 | 0.4773 | 0.3095 |
| `HAR+season` | 0.2011 | 0.2275 | 0.3331 | 0.4775 | 0.3100 |
| `HAR` | 0.2034 | 0.2286 | 0.3337 | 0.4782 | 0.3111 |
| `ewma5*season_wk` | 0.2215 | 0.2352 | 0.3475 | 0.4889 | 0.3234 |
| `ewma5*season` | 0.2219 | 0.2362 | 0.3476 | 0.4883 | 0.3237 |
| `ewma5` | 0.2211 | 0.2363 | 0.3489 | 0.4906 | 0.3244 |
| `ewma2` | 0.2511 | 0.2478 | 0.3456 | 0.4801 | 0.3313 |
| `ewma15*season` | 0.2219 | 0.2561 | 0.3841 | 0.5295 | 0.3481 |
| `ewma15*season_wk` | 0.2211 | 0.2557 | 0.3839 | 0.5311 | 0.3481 |
| `ewma15` | 0.2208 | 0.2561 | 0.3836 | 0.5335 | 0.3487 |
| `ewma60*season_wk` | 0.2596 | 0.3122 | 0.4491 | 0.6039 | 0.4064 |
| `ewma60*season` | 0.2647 | 0.3150 | 0.4539 | 0.6070 | 0.4103 |
| `ewma60` | 0.2819 | 0.3307 | 0.4607 | 0.6189 | 0.4233 |
| `implied|HAR+season_wk` (market) | 0.2319 | 0.3526 | 0.6402 | 0.6494 | 0.4688 |
| `const24h` | 0.5371 | 0.6057 | 0.7398 | 0.8998 | 0.6958 |

**Chosen default: `HAR+season_wk`**, the best forecaster that uses BRTI only. `blend(HAR+season_wk, implied)` scores 0.0006 lower but reads market quotes; the default must not, because Phase 4 (R2/R3) tests whether the model adds information *beyond* the market price. Day-clustered SE of each QLIKE difference vs the default, calibration of the variance level (mean v̂ / mean RV, 1 = unbiased) and RMSE of annualized vol (points):

| forecaster | ΔQLIKE vs default | SE | mean v̂ / mean RV | RMSE vol (pts) |
|---|---|---|---|---|
| `blend(HAR+season_wk, implied)` (market) | -0.0006 | 0.0003 | 0.952 | 18.4 |
| **`HAR+season_wk`** | +0.0000 | 0.0000 | 0.969 | 18.4 |
| `HAR+season` | +0.0005 | 0.0002 | 0.964 | 18.5 |
| `HAR` | +0.0016 | 0.0003 | 0.964 | 18.5 |
| `ewma5*season_wk` | +0.0139 | 0.0019 | 1.122 | 19.7 |
| `ewma5*season` | +0.0141 | 0.0021 | 1.129 | 20.0 |
| `ewma5` | +0.0148 | 0.0018 | 1.119 | 19.8 |
| `ewma2` | +0.0218 | 0.0019 | 1.112 | 18.3 |
| `ewma15*season` | +0.0385 | 0.0030 | 1.145 | 23.4 |
| `ewma15*season_wk` | +0.0386 | 0.0028 | 1.126 | 22.8 |
| `ewma15` | +0.0392 | 0.0027 | 1.119 | 23.2 |
| `ewma60*season_wk` | +0.0969 | 0.0047 | 1.133 | 25.8 |
| `ewma60*season` | +0.1008 | 0.0050 | 1.163 | 26.8 |
| `ewma60` | +0.1137 | 0.0049 | 1.118 | 27.1 |
| `implied|HAR+season_wk` (market) | +0.1593 | 0.0444 | 91.650 | 431.0 |
| `const24h` | +0.3862 | 0.0181 | 1.113 | 32.2 |

Forecaster names: `const24h` trailing 24 h; `ewmaN` EWMA of per-minute variance, half-life N min; `*season` deseasonalized by the median quarter-hour profile of the previous 14 days, `*season_wk` with separate weekday/weekend profiles; `HAR` log-HAR on RV over [1, 5, 30, 240] min per τ (+ log seasonal factor); `implied|X` candle-implied σ where identified, else X; `blend` log-linear mix of HAR+season_wk and implied, fitted per τ.

## Where the market-implied σ exists

The candle mid identifies σ at 48.6% of checkpoints. Reasons when it doesn't (all checkpoints): ok 46.5%, p_range 36.9%, near_half 9.9%, spread 6.2%, no_candle 0.5%, sign_mismatch 0.0%.

QLIKE on that subset only:

| forecaster | τ=600 | τ=300 | τ=120 | τ=60 | all |
|---|---|---|---|---|---|
| `blend(HAR+season_wk, implied)` (market) | 0.1935 | 0.2227 | 0.3310 | 0.5203 | 0.2571 |
| **`HAR+season_wk`** | 0.1954 | 0.2228 | 0.3336 | 0.5203 | 0.2583 |
| `HAR+season` | 0.1963 | 0.2229 | 0.3351 | 0.5202 | 0.2590 |
| `HAR` | 0.1985 | 0.2241 | 0.3350 | 0.5208 | 0.2602 |
| `ewma5*season_wk` | 0.2159 | 0.2319 | 0.3470 | 0.5105 | 0.2709 |
| `ewma5*season` | 0.2183 | 0.2314 | 0.3468 | 0.5095 | 0.2715 |
| `ewma5` | 0.2170 | 0.2315 | 0.3490 | 0.5141 | 0.2718 |
| `ewma2` | 0.2404 | 0.2441 | 0.3486 | 0.5142 | 0.2850 |
| `ewma15` | 0.2194 | 0.2474 | 0.3826 | 0.5558 | 0.2882 |
| `ewma15*season` | 0.2214 | 0.2482 | 0.3824 | 0.5466 | 0.2884 |
| `ewma15*season_wk` | 0.2187 | 0.2503 | 0.3838 | 0.5503 | 0.2887 |
| `ewma60*season_wk` | 0.2529 | 0.2977 | 0.4472 | 0.6247 | 0.3365 |
| `ewma60*season` | 0.2613 | 0.2973 | 0.4530 | 0.6245 | 0.3405 |
| `ewma60` | 0.2775 | 0.3080 | 0.4573 | 0.6305 | 0.3517 |
| `implied|HAR+season_wk` (market) | 0.2387 | 0.4030 | 1.1765 | 1.5814 | 0.5860 |
| `implied (raw)` | 0.2387 | 0.4030 | 1.1765 | 1.5814 | 0.5860 |
| `const24h` | 0.5140 | 0.5461 | 0.7095 | 0.8706 | 0.5920 |

σ_imp / σ̂(HAR+season_wk) on that subset: median **0.979**, IQR 0.861–1.118. A median above 1 means the market prices more vol than forecast (Phase 4 R4 studies this on tick data). The candle-implied σ has extreme outliers (max ratio 2059×; mean v̂/RV of `implied|…` above): a minute-close quote is often stale against BRTI at t, worst at τ ≤ 120 s where the price is very sensitive to S. Raw implied σ is therefore a poor forecaster on its own, but it still adds a little in the blend.

## SE(σ̂) for HAR+season_wk

e = ln(√RV / σ̂). The raw std includes the sampling noise of RV itself (large for short windows); the corrected column removes the Gaussian sampling noise and is the forecast error to use for θ in §3.6 (fat tails make the true noise larger, so the corrected value is conservative).

| τ (s) | n | mean e | std e (raw) | RV sampling noise | **SE(σ̂) corrected** |
|---|---|---|---|---|---|
| 600 | 19,380 | -0.078 | 0.277 | 0.030 | **0.275** |
| 300 | 19,336 | -0.096 | 0.298 | 0.043 | **0.295** |
| 120 | 19,406 | -0.149 | 0.371 | 0.075 | **0.364** |
| 60 | 19,424 | -0.217 | 0.464 | 0.123 | **0.447** |

## Seasonality

![seasonality](seasonality.png)

![daily vol](daily_vol.png)

Runtime 33 s.
