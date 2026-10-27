# kalshi-research

Research and trading code for Kalshi's 15-minute Bitcoin markets (`KXBTC15M`).

## Environments

- **Recorder:** `record_live.py` runs on the base conda env (`%USERPROFILE%\miniconda3\python.exe`).
- **Research (`kbt`):** `conda env create -f environment.yml`, then `conda activate kbt`. Tests: `pytest -q`.

## Keep the recorder running 24/7

Calibration needs thousands of markets (96 per day), so the recorder should run for at least 4–6 weeks
without breaks. The Phase 1 quality reports show it currently runs about 8–10 h a day, with 10–14 h
gaps (PC asleep or switched off, or the recorder stopped).

1. **Stop the PC from sleeping** while plugged in. In an admin terminal:

   ```
   powercfg /change standby-timeout-ac 0
   powercfg /change hibernate-timeout-ac 0
   ```

   Or use *Settings → System → Power → Screen and sleep → "When plugged in, put my device to sleep after" → Never*.

2. **Keep the clock in sync.** The PC clock drifts by about 0.15 s an hour and was seen up to
   2.7 s off Kalshi (`reports/phase1/latency.md`). Turn on *Settings → Time & language → Date & time →
   Set time automatically*, and resync now in an admin terminal: `w32tm /resync`. Research code uses
   exchange timestamps, so drift only affects latency measurement and live trading.

3. **Run the watchdog from Task Scheduler.** `run_recorder.bat` restarts `record_live.py` 10 s after
   it exits and appends everything to `data\record_live.log`.
   - Open *Task Scheduler → Create Task…*
   - *General:* name `kalshi recorder`; select *Run only when user is logged on* (simplest, credentials
     come from `.env` in the repo).
   - *Triggers:* *New… → Begin the task: At log on* (your user).
   - *Actions:* *New… → Start a program*: `C:\Users\nicol\programming_stuff\kalshi-research\run_recorder.bat`,
     *Start in*: `C:\Users\nicol\programming_stuff\kalshi-research`.
   - *Conditions:* clear *Start the task only if the computer is on AC power*; check *Wake the computer
     to run this task*.
   - *Settings:* check *If the task fails, restart every 1 minute* (up to 999 times); clear *Stop the task
     if it runs longer than …*; *If the task is already running: Do not start a new instance*.

   If the recorder is already running in a terminal, stop it (Ctrl+C) before starting the task, so
   two recorders don't append to the same files.

4. **Check it daily:** `python -m kbt.io.convert --all`, `python -m kbt.book.orderbook --all`,
   `python -m kbt.timeutil --all` and `python -m kbt.io.quality --all` (kbt env), then read
   `reports/phase1/quality_<date>.md`. A healthy day has ~96 usable markets.

## Data pipeline (Phase 1)

| step | command (kbt env) | output |
|---|---|---|
| raw → parquet | `python -m kbt.io.convert --all` | `data/parquet/<date>/*.parquet` |
| order book | `python -m kbt.book.orderbook --all` | `book_top.parquet`, `book_checks.parquet` |
| clock & latency | `python -m kbt.timeutil --all` | `clock_offset.parquet`, `reports/phase1/latency.md` |
| data quality | `python -m kbt.io.quality --all` | `reports/phase1/quality_<date>.md`, `data/parquet/market_quality.parquet` |
| history | `python -m kbt.io.hist_fetch --markets --candles --brti --settle-check` | `data/hist/` |

The current UTC day is never converted (the recorder is still writing it) unless `--include-today` is passed.
