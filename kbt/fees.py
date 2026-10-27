"""Kalshi trade fees (plan §3.5).

    fee_taker = ceil_to_rounding(M_taker * 0.07   * C * P * (1 - P))
    fee_maker = ceil_to_rounding(M_maker * 0.0175 * C * P * (1 - P))   (only if fees.maker_pays)

C = contracts in the order, P = price in dollars. Fees round up per order, so small orders
pay proportionally more. Rates, multipliers and the rounding step come from config.yaml
(`fees`); the rounding step is to be confirmed against real fills in Phase 8.
"""
import numpy as np

_EPS = 1e-9          # absorbs float error before ceil: 0.07 * 100 * 0.25 must give 1.75, not 1.76


def _ceil_to(x, step):
    return np.ceil(np.asarray(x, dtype="float64") / step - _EPS) * step


def taker_fee(contracts, price, cfg_fees):
    """Fee in $ for one taker order of `contracts` at `price` (vectorized)."""
    c, p = np.asarray(contracts, dtype="float64"), np.asarray(price, dtype="float64")
    raw = cfg_fees.multiplier_taker * cfg_fees.taker_rate * c * p * (1 - p)
    fee = np.where(c > 0, _ceil_to(raw, cfg_fees.rounding), 0.0)
    return fee if fee.ndim else float(fee)


def maker_fee(contracts, price, cfg_fees):
    """Fee in $ for one resting order filled for `contracts` at `price`; 0 unless fees.maker_pays."""
    c, p = np.asarray(contracts, dtype="float64"), np.asarray(price, dtype="float64")
    if not cfg_fees.maker_pays:
        fee = np.zeros(np.broadcast(c, p).shape)
    else:
        raw = cfg_fees.multiplier_maker * cfg_fees.maker_rate * c * p * (1 - p)
        fee = np.where(c > 0, _ceil_to(raw, cfg_fees.rounding), 0.0)
    return fee if fee.ndim else float(fee)


def taker_fee_per_contract(contracts, price, cfg_fees):
    """Fee per contract for an order of `contracts` (NaN when contracts == 0)."""
    c = np.asarray(contracts, dtype="float64")
    with np.errstate(invalid="ignore", divide="ignore"):
        out = np.where(c > 0, taker_fee(c, price, cfg_fees) / c, np.nan)
    return out if out.ndim else float(out)
