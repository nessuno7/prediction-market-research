import numpy as np
import pandas as pd
import pytest

from kbt.config import load_config
from kbt.fees import taker_fee_per_contract
from kbt.research.common import tau_bucket
from kbt.research.trading import GATE_SIZE, signals, summarize

CFG = load_config()


def frame(p, bid, ask, y, t, ticker="M1", qty=100.0):
    n = len(p)
    return pd.DataFrame({"ticker": ticker, "date": "2026-10-21", "t_ms": t, "tau_s": 300.0, "z": 0.0,
                         "p_model": p, "bid": bid, "ask": ask, "y": y, "bid_qty": qty, "ask_qty": qty})


def test_yes_edge_pnl_and_episodes():
    # model 0.60 vs ask 0.50 for 3 consecutive seconds, then a gap, then again: 2 opportunities
    t = np.array([0, 1000, 2000, 10_000], dtype="int64")
    D = frame([0.6] * 4, [0.48] * 4, [0.50] * 4, [1] * 4, t)
    S = signals(D, "p_model", 0.01, CFG, 1000, need_size=True)
    fee = taker_fee_per_contract(GATE_SIZE, 0.5, CFG.fees)
    assert set(S.side) == {"yes"}
    assert S.edge.iloc[0] == pytest.approx(0.6 - 0.5 - fee)
    assert S.pnl.iloc[0] == pytest.approx(1 - 0.5 - fee)
    assert S.episode.nunique() == 2
    s = summarize(S, n_days=1, nb=200)
    assert s["opportunities/day"] == 2 and s["signals/day"] == 4


def test_no_side_and_size_filter():
    t = np.array([0, 1000], dtype="int64")
    D = frame([0.30, 0.30], [0.40, 0.40], [0.42, 0.42], [0, 0], t)
    D.loc[1, "bid_qty"] = 10                     # second second: too little size at the bid
    S = signals(D, "p_model", 0.01, CFG, 1000, need_size=True)
    fee = taker_fee_per_contract(GATE_SIZE, 0.6, CFG.fees)
    assert list(S.side) == ["no"]
    assert S.edge.iloc[0] == pytest.approx(0.40 - 0.30 - fee)
    assert S.pnl.iloc[0] == pytest.approx(0.40 - 0 - fee)


def test_no_signal_below_threshold_and_tau_buckets():
    D = frame([0.505], [0.49], [0.50], [1], np.array([0], dtype="int64"))
    assert len(signals(D, "p_model", 0.01, CFG, 1000, need_size=True)) == 0
    assert list(tau_bucket([0, 59.9, 60, 450, 900])) == ["[0,60)", "[0,60)", "[60,180)", "[450,900]", "[450,900]"]
