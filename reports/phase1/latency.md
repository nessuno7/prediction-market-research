# Phase 1.2: clock offset and feed latency

Days: 2026-10-25

## Local clock offset (Kalshi time − PC time)

`offset_ms` = per-minute rolling median of `received_at − recv_ts_ms` on BRTI 1 Hz rows (60 s window). Positive = PC clock behind Kalshi.

| day | minutes | median offset ms | p5 | p95 | min | max | median env_ms |
|---|---|---|---|---|---|---|---|
| 2026-10-25 | 260 | 602 | -204 | 828 | -225 | 848 | 621 |

## One-way feed latency (ms)

Latency = `recv_ts_ms + offset − exchange_ts`, exchange_ts = `sending_ts_ms` (book), `ts_ms` (book_event: the delta's matching-engine time, which is the book clock in book_top; trades; ticker), `received_at` (BRTI 5 Hz).

- **vs BRTI path** (`offset_ms`): relative to BRTI delivery, which is ≈0 by construction.
- **vs best case** (`env_ms`): excess over the fastest book message of the same minute. Lower bound on true latency, which also includes the unknown minimum network delay.

### vs BRTI path

| feed | n | p1 | p50 | p90 | p99 | p99.9 | max |
|---|---|---|---|---|---|---|---|
| book | 7,642,902 | -16 | -3 | 3 | 55 | 151 | 330 |
| book_event | 7,642,902 | -10 | 3 | 9 | 65 | 193 | 840 |
| trades | 653,240 | -10 | 3 | 9 | 49 | 148 | 827 |
| ticker | 15,383 | 7 | 52 | 122 | 377 | 838 | 1038 |
| brti_5hz | 76,995 | -13 | 0 | 4 | 32 | 103 | 316 |

### vs best case

| feed | n | p1 | p50 | p90 | p99 | p99.9 | max |
|---|---|---|---|---|---|---|---|
| book | 7,645,888 | 2 | 15 | 20 | 73 | 175 | 420 |
| book_event | 7,645,888 | 7 | 20 | 27 | 83 | 217 | 851 |
| trades | 653,246 | 7 | 20 | 26 | 66 | 164 | 838 |
| ticker | 15,385 | 23 | 69 | 138 | 393 | 854 | 1055 |
| brti_5hz | 77,002 | 5 | 17 | 22 | 49 | 121 | 405 |

## Recommendation

- Enable Windows time sync and resync before recording sessions: run `w32tm /resync` in an admin terminal (and check *Settings → Time & language → Date & time → Set time automatically*).
- The backtest latency model (Phase 5) should sample book latency from the `env_ms` distribution plus `backtest.latency_ms` for compute and order round trip.

![latency](latency.png)
