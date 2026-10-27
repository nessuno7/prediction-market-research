from dataclasses import replace

import numpy as np
import pytest

from kbt.config import load_config
from kbt.fees import maker_fee, taker_fee, taker_fee_per_contract

FEES = load_config().fees          # taker 0.07, rounding $0.01


# hand calculations: 0.07 * C * P(1-P), rounded up to the cent
@pytest.mark.parametrize("c, p, want", [
    (1, 0.50, 0.02),      # 0.0175 -> 0.02
    (10, 0.50, 0.18),     # 0.175  -> 0.18
    (100, 0.50, 1.75),    # 1.75 exactly (no float bump to 1.76)
    (1, 0.05, 0.01),      # 0.003325 -> 0.01
    (10, 0.05, 0.04),     # 0.03325 -> 0.04
    (100, 0.05, 0.34),    # 0.3325 -> 0.34
    (1, 0.95, 0.01),
    (10, 0.95, 0.04),
    (100, 0.95, 0.34),
])
def test_taker_fee_hand_calcs(c, p, want):
    assert taker_fee(c, p, FEES) == pytest.approx(want, abs=1e-12)


def test_vectorized_and_zero_contracts():
    f = taker_fee(np.array([0, 1, 100]), 0.5, FEES)
    np.testing.assert_allclose(f, [0, 0.02, 1.75])
    assert np.isnan(taker_fee_per_contract(0, 0.5, FEES))
    assert taker_fee_per_contract(100, 0.5, FEES) == pytest.approx(0.0175)
    assert taker_fee_per_contract(1, 0.5, FEES) == pytest.approx(0.02)


def test_symmetric_in_price():
    p = np.linspace(0.01, 0.99, 99)
    np.testing.assert_allclose(taker_fee(37, p, FEES), taker_fee(37, 1 - p, FEES))


def test_maker_fee_switch_and_fine_rounding():
    assert maker_fee(100, 0.5, FEES) == 0.0
    paying = replace(FEES, maker_pays=True)
    assert maker_fee(100, 0.5, paying) == pytest.approx(0.44)   # 0.4375 -> 0.44
    fine = replace(FEES, rounding=0.0001)
    assert taker_fee(1, 0.5, fine) == pytest.approx(0.0175)
