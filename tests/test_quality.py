import numpy as np
import pandas as pd
import pytest

from kbt.io.quality import _intervals, brti_lateness, strike_chain


def test_intervals():
    ts = np.arange(0, 1000, 100)
    flag = np.array([0, 1, 1, 0, 0, 1, 0, 0, 1, 1], dtype=bool)
    iv = _intervals(ts, flag, 100)
    assert list(iv["start_ms"]) == [100, 500, 800]
    assert list(iv["end_ms"]) == [300, 600, 1000]
    assert len(_intervals(ts, np.zeros(10, bool), 100)) == 0


def test_brti_lateness_flags_backlog_only():
    t0 = 1792557600000
    ts = t0 + np.arange(0, 600_000, 200)
    recv = ts + 50 - 400  # normal delivery on a clock 400 ms behind
    recv = recv.copy()
    stall = (ts >= t0 + 300_000) & (ts < t0 + 310_000)  # 10 s of data delivered 12 s late
    recv[stall] = t0 + 310_000 + 2_000 + 50 - 400
    df = pd.DataFrame({"ts_ms": ts, "received_at": ts + 30, "recv_ts_ms": recv})
    late = brti_lateness(df, 2000)
    assert late[stall].mean() > 0.95
    assert not late[~stall].any()


def test_strike_chain():
    mk = pd.DataFrame({"ticker": ["a", "b", "c", "d"], "open_ms": [0, 900, 1800, 3600],
                       "close_ms": [900, 1800, 2700, 4500],
                       "floor_strike": [100.0, 101.25, 102.0, 99.0],
                       "expiration_value": [101.25, 103.0, 99.0, 98.0]})
    ok = strike_chain(mk, ["b", "c", "d"])
    assert ok["b"] == 1.0 and ok["c"] == 0.0 and np.isnan(ok["d"])  # d: no market closing at its open
