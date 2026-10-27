import numpy as np
import pandas as pd
import pytest

from kbt.io.hist_fetch import candle_rows, market_row, parse_cf_points, round_half_up_cents, settle_values

T = 1792558800000  # a quarter hour


def test_parse_cf_points():
    js = {"data": {"serverTime": "x", "payload": [{"time": T, "value": "79719.66"},
                                                  {"time": T + 200, "value": "79719.50"}]}}
    df = parse_cf_points(js)
    assert df["ts_ms"].dtype == "int64" and list(df["value"]) == [79719.66, 79719.50]
    assert len(parse_cf_points({"data": {"payload": []}})) == 0


def test_settle_window_is_t_minus_60_to_t_minus_1():
    # 5 Hz ticks; whole-second ticks carry their offset from T so the mean is checkable
    ts = np.arange(T - 120_000, T + 10_000, 200)
    val = np.where(ts % 1000 == 0, (ts - T) / 1000.0, 1e6)  # sub-second ticks must be ignored
    ticks = pd.DataFrame({"ts_ms": ts, "value": val})
    mean, n = settle_values(ticks, np.array([T]))
    assert n[0] == 60
    assert mean[0] == pytest.approx(np.mean(np.arange(-60, 0)))  # T-60 included, T excluded
    mean, _ = settle_values(ticks, np.array([T]), end_offset_s=0)  # the streamed settle_avg window
    assert mean[0] == pytest.approx(np.mean(np.arange(-59, 1)))


def test_settle_counts_missing_ticks():
    ts = np.arange(T - 60_000, T, 1000)
    ticks = pd.DataFrame({"ts_ms": ts[5:], "value": 1.0})
    mean, n = settle_values(ticks, np.array([T, T + 900_000]))
    assert n[0] == 55 and mean[0] == 1.0
    assert n[1] == 0 and np.isnan(mean[1])


def test_market_and_candle_rows():
    m = {"ticker": "KXBTC15M-X", "open_time": "2026-10-27T00:00:00Z", "close_time": "2026-10-27T00:15:00Z",
         "floor_strike": 80004.42, "expiration_value": "80010.1", "result": "yes", "status": "finalized",
         "volume_fp": "10.5", "open_interest_fp": "2", "settlement_ts": "2026-10-27T00:15:05.20259+00:00"}
    r = market_row(m, "live")
    assert r["close_ms"] - r["open_ms"] == 900_000
    assert r["settlement_ms"] == r["close_ms"] + 5202
    assert r["expiration_value"] == 80010.1
    js = {"candlesticks": [{"end_period_ts": 1793059260, "volume_fp": "1.5", "open_interest_fp": "2",
                            "price": {"close_dollars": "0.53", "previous_dollars": None},
                            "yes_bid": {"close_dollars": "0.52"}, "yes_ask": {"close_dollars": "0.53"}}]}
    c = candle_rows("KXBTC15M-X", js)[0]
    assert c["yes_bid_close"] == 0.52 and c["price_close"] == 0.53 and np.isnan(c["price_previous"])


def test_round_half_up_cents():
    assert list(round_half_up_cents([86129.305, 84621.875, 1.004, 1.0049, 2.675])) == [86129.31, 84621.88, 1.0, 1.0, 2.68]
