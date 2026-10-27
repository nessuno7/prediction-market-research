# Phase 1 summary: data layer

## 1.1 Raw → parquet

| day | book deltas | trades | ticker | BRTI 5 Hz | BRTI 1 Hz | settled markets | convert s |
|---|---|---|---|---|---|---|---|
| 2026-10-21 | 20,237,111 | 1,286,670 | 25,734 | 142,144 | 28,428 | 46 | 66.6 |
| 2026-10-22 | 23,288,731 | 1,368,552 | 31,245 | 156,076 | 31,216 | 43 | 106.4 |
| 2026-10-23 | 18,564,770 | 1,231,149 | 25,707 | 128,617 | 25,723 | 43 | 178.6 |
| 2026-10-24 | 17,987,896 | 1,736,001 | 35,888 | 179,537 | 35,906 | 52 | 216.8 |
| 2026-10-25 | 7,645,888 | 653,246 | 15,385 | 77,002 | 15,400 | 32 | 30.6 |
| 2026-10-26 | 9,144,935 | 608,289 | 13,612 | 68,060 | 13,611 | 27 | 86.7 |

All complete raw days converted (6); not converted: ['2026-10-27'] (current UTC day, still being written).

## 1.3 Order-book reconstruction

Book vs ticker channel: share of ticker messages (before close, valid book) whose `yes_bid` and `yes_ask` equal the reconstructed best bid/ask at the message's `ts_ms`. **Target ≥ 99 %.**

| day | checks (valid book) | bid | ask | both | seq gaps | new connections | neg. levels | replay s |
|---|---|---|---|---|---|---|---|---|
| 2026-10-21 | 23,606 | 99.9492% | 99.9407% | 99.9153% | 0 | 8 | 0 | 20.7 |
| 2026-10-22 | 31,181 | 99.9711% | 99.9615% | 99.9519% | 0 | 5 | 0 | 23.5 |
| 2026-10-23 | 25,670 | 99.9494% | 99.9649% | 99.9377% | 0 | 4 | 0 | 16.3 |
| 2026-10-24 | 35,842 | 99.9526% | 99.9581% | 99.9275% | 0 | 7 | 0 | 14.9 |
| 2026-10-25 | 15,365 | 99.9610% | 99.9544% | 99.9219% | 0 | 4 | 0 | 6.4 |
| 2026-10-26 | 13,593 | 99.9559% | 99.9706% | 99.9485% | 0 | 3 | 0 | 6.1 |

**All days: 99.9339% of 145,257 checks agree on both sides.**

## 1.2 Clock offset and latency

See [latency.md](latency.md).

## 1.5 Data quality

| day | markets overlapping recording | usable | median coverage | report |
|---|---|---|---|---|
| 2026-10-21 | 74 | 20 | 0.002 | [quality_2026-10-21.md](quality_2026-10-21.md) |
| 2026-10-22 | 74 | 30 | 0.029 | [quality_2026-10-22.md](quality_2026-10-22.md) |
| 2026-10-23 | 87 | 25 | 0.000 | [quality_2026-10-23.md](quality_2026-10-23.md) |
| 2026-10-24 | 90 | 34 | 0.000 | [quality_2026-10-24.md](quality_2026-10-24.md) |
| 2026-10-25 | 69 | 14 | 0.000 | [quality_2026-10-25.md](quality_2026-10-25.md) |
| 2026-10-26 | 28 | 13 | 0.500 | [quality_2026-10-26.md](quality_2026-10-26.md) |

- Usable markets: **136** of 422.
- Strike chain `floor_strike[i] == expiration_value[i-1]`: 421/421.
- Streamed final `settle_avg` − `expiration_value`: mean +0.012, std 0.390, max |·| 1.15 (n = 164).
- Official rule recomputed from the stream (1 s ticks T−60…T−1, half-up to the cent) equals `expiration_value` in 165/165 markets.

## 1.4 History

### CF Benchmarks passthrough probe

| host | status | ticks/hour | spacing | lookback (days: status, ticks/hour) |
|---|---|---|---|---|
| https://external-api.kalshi.com | 200 | 18000 | 200.0 ms | 1: 200/18000, 7: 200/18000, 30: 200/18000, 90: 200/18000, 180: 200/3600, 365: 200/3600, 730: 200/3600 |
| https://api.elections.kalshi.com | 200 | 18000 | 200.0 ms | 1: 200/18000, 7: 200/18000, 30: 200/18000, 90: 200/18000, 180: 200/3600, 365: 200/3600, 730: 200/3600 |

Access: **yes** (both hosts). Kalshi historical-tier cutoff `market_settled_ts` = 2026-08-27T00:00:00Z.

- Settled markets: **29,911** (2025-12-10 → 2026-10-27; 23,462 historical tier, 6,449 live); 29,553 with a strike, 27,095 with an expiration value.
- 1-min candles: **446,265** rows for 29,807 markets (104 markets returned no candles).
- Historical BRTI at 1 s: 159 days (2025-12-10 → 2026-05-17), 13,731,107 ticks.
- Historical BRTI at 200 ms: 162 days (2026-05-18 → 2026-10-26), 69,656,613 ticks.

### Settlement check

Official rule (mean of the 1 s CF ticks T−60 … T−1, rounded half up to the cent) recomputed from historical CF ticks for 27,065 markets with all 60 ticks:

| period | markets | exact to the cent | within 1 cent | half-cent ties | ties exact |
|---|---|---|---|---|---|
| before 2026-09 | 21,755 | 99.22% | 99.99% | 334 | 50% |
| from 2026-09 | 5,310 | 100.00% | 100.00% | 87 | 100% |
| all | 27,065 | 99.37% | 99.99% | 421 | 60% |

Ties land on either side about half the time before September 2026 whatever the rounding rule, so the older CF history appears to carry less precision than Kalshi used; from September 2026 half up matches every tie. Misses larger than 1 cent: 2 (KXBTC15M-26APR241400-00 +0.07, KXBTC15M-26MAY190515-15 +3.15).

`result == (mean ≥ floor_strike)`: 99.996% of 27,004 markets with a strike (misses: KXBTC15M-26APR131115-15).

![hist](hist_coverage.png)
