# Phase 1.2: clock offset and feed latency

Days: 2026-10-21, 2026-10-22, 2026-10-23, 2026-10-24, 2026-10-25, 2026-10-26

## Local clock offset (Kalshi time − PC time)

`offset_ms` = per-minute rolling median of `received_at − recv_ts_ms` on BRTI 1 Hz rows (60 s window). Positive = PC clock behind Kalshi.

| day | minutes | median offset ms | p5 | p95 | min | max | median env_ms |
|---|---|---|---|---|---|---|---|
| 2026-10-21 | 480 | 2010 | -707 | 2668 | -741 | 2695 | 2062 |
| 2026-10-22 | 525 | -122 | -485 | 2210 | -348989 | 2767 | -102 |
| 2026-10-23 | 433 | 348 | 199 | 1432 | 178 | 1468 | 367 |
| 2026-10-24 | 605 | -102 | -343 | 1255 | -392 | 1649 | -91 |
| 2026-10-25 | 260 | 602 | -204 | 828 | -225 | 848 | 621 |
| 2026-10-26 | 230 | 763 | -19 | 925 | -51524 | 1526 | 782 |

## One-way feed latency (ms)

Latency = `recv_ts_ms + offset − exchange_ts`, exchange_ts = `sending_ts_ms` (book), `ts_ms` (book_event: the delta's matching-engine time, which is the book clock in book_top; trades; ticker), `received_at` (BRTI 5 Hz).

- **vs BRTI path** (`offset_ms`): relative to BRTI delivery, which is ≈0 by construction.
- **vs best case** (`env_ms`): excess over the fastest book message of the same minute. Lower bound on true latency, which also includes the unknown minimum network delay.

### vs BRTI path

| feed | n | p1 | p50 | p90 | p99 | p99.9 | max |
|---|---|---|---|---|---|---|---|
| book | 96,865,952 | -15 | -3 | 2 | 78 | 280362 | 300000 |
| book_event | 96,865,952 | -10 | 2 | 9 | 91 | 280369 | 300000 |
| trades | 6,883,889 | -10 | 3 | 9 | 83 | 241897 | 300000 |
| ticker | 147,569 | 6 | 48 | 107 | 526 | 239243 | 300000 |
| brti_5hz | 751,426 | -12 | 0 | 4 | 53 | 236815 | 300000 |

### vs best case

| feed | n | p1 | p50 | p90 | p99 | p99.9 | max |
|---|---|---|---|---|---|---|---|
| book | 96,869,331 | 1 | 12 | 20 | 98 | 280371 | 300000 |
| book_event | 96,869,331 | 6 | 18 | 27 | 112 | 280376 | 300000 |
| trades | 6,883,907 | 6 | 18 | 27 | 106 | 241907 | 300000 |
| ticker | 147,571 | 20 | 63 | 123 | 549 | 239253 | 300000 |
| brti_5hz | 748,436 | 4 | 15 | 23 | 75 | 237412 | 300000 |

## Recommendation

- Enable Windows time sync and resync before recording sessions: run `w32tm /resync` in an admin terminal (and check *Settings → Time & language → Date & time → Set time automatically*).
- The backtest latency model (Phase 5) should sample book latency from the `env_ms` distribution plus `backtest.latency_ms` for compute and order round trip.

![latency](latency.png)
