import numpy as np
import pandas as pd
import pytest

from kbt.timeutil import LatencyHist, add_book_envelope, estimate_clock_offset, latency_ms, minute_of

T0 = 1792557600000  # minute aligned


def brti_rows(n_s, offset_ms, delivery_ms=30, jitter=None):
    """BRTI 1 Hz rows: Kalshi receives at received_at, we get it delivery_ms later on a
    clock that is `offset_ms` behind Kalshi."""
    rcv = T0 + np.arange(n_s) * 1000 + 80
    lat = delivery_ms + (jitter if jitter is not None else 0)
    recv_local = rcv + lat - offset_ms
    return pd.DataFrame({"received_at": rcv, "recv_ts_ms": recv_local})


def test_offset_recovers_skew_minus_delivery():
    rng = np.random.default_rng(0)
    df = brti_rows(600, offset_ms=420, delivery_ms=30, jitter=rng.exponential(5, 600).round())
    off = estimate_clock_offset(df, 60)
    assert len(off) == 10
    assert list(off["minute_ms"]) == [T0 + i * 60000 for i in range(10)]
    # median of received_at - recv = offset - delivery - median jitter
    assert off["offset_ms"].iloc[1:].between(420 - 30 - 6, 420 - 30).all()


def test_offset_robust_to_outage_outlier():
    df = brti_rows(300, offset_ms=400)
    df.loc[100, "recv_ts_ms"] += 216_000  # one buffered message, as seen on 2026-10-21
    off = estimate_clock_offset(df, 60)
    assert (off["offset_ms"] == 370).all()


def test_latency_and_envelope():
    off = pd.DataFrame({"minute_ms": [T0, T0 + 60000], "offset_ms": [400.0, 410.0], "n": [60, 60]})
    recv = np.array([T0 + 10, T0 + 60010, T0 + 30 * 60000])
    sent = recv + 400 - np.array([25, 30, 0])
    lat = latency_ms(recv, sent, off)
    assert lat[0] == 25 and lat[1] == 40
    assert lat[2] != lat[2]  # beyond max_gap_min -> NaN
    env = add_book_envelope(off, minute_of(recv), sent - recv)
    assert env.loc[env.minute_ms == T0, "env_ms"].item() == 375


def test_latency_hist_quantiles():
    h = LatencyHist()
    h.add(np.arange(1, 101))
    h.add([np.nan, 1e9])
    assert h.n == 101 and h.n_nan == 1
    assert h.quantile(0.5) == pytest.approx(51, abs=1)
    s = h.summary()
    assert s["min"] == 1 and s["max"] == 300_000  # clipped to histogram range
