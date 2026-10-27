"""Implied volatility from a market probability (plan §3.2).

Inverting p = F((E[A] - K) / sqrt(sigma^2 V1 + sigma_settle^2)) gives the closed form

    sigma^2 = ((E[A] - K)^2 / F^-1(p)^2 - sigma_settle^2) / V1

which reduces to the plan's (E[A] - K) / (sqrt(V1) F^-1(p)) when sigma_settle = 0.
Rows where sigma is not identified get NaN and a reason code (see REASONS).
"""
import numpy as np

from kbt.model.pricing import END_OFFSET_S, WINDOW_S, _check_nu, _ppf, mean_var

OK, P_RANGE, SPREAD, NEAR_HALF, SIGN, NO_VARIANCE, SETTLE_NOISE = range(7)
REASONS = ("ok", "p_range", "spread", "near_half", "sign_mismatch", "no_variance", "settle_noise")


def microprice(bid, ask, bid_size, ask_size):
    """Size-weighted microprice (b Q_a + a Q_b) / (Q_a + Q_b); the mid when both sizes are 0."""
    bid, ask = np.asarray(bid, dtype="float64"), np.asarray(ask, dtype="float64")
    qb, qa = np.asarray(bid_size, dtype="float64"), np.asarray(ask_size, dtype="float64")
    q = qa + qb
    with np.errstate(divide="ignore", invalid="ignore"):
        mp = (bid * qa + ask * qb) / q
    return np.where(q > 0, mp, (bid + ask) / 2)


def implied_sigma(p_mkt, S, K, t_ms, close_ms, settle_sum=0.0, settle_n=0, sigma_settle=0.005, drift=0.0,
                  spread=None, cdf="normal", nu=None, min_abs_z=0.25, p_min=0.03, p_max=0.97, max_spread=0.04,
                  window_s=WINDOW_S, end_offset_s=END_OFFSET_S):
    """Return (sigma, reason) arrays. sigma is NaN unless reason == OK.

    Reasons, checked in this order (first failure wins):
      p_range       p outside [p_min, p_max]
      spread        spread given and > max_spread
      near_half     |F^-1(p)| < min_abs_z: sigma barely moves p
      sign_mismatch sign(E[A] - K) != sign(p - 0.5): the market prices a move BRTI hasn't made
      no_variance   no samples left to come (V1 == 0)
      settle_noise  settlement noise alone already exceeds what p implies
    """
    _check_nu(cdf, nu)
    p = np.asarray(p_mkt, dtype="float64")
    diff, v1, _ = mean_var(S, K, t_ms, close_ms, 0.0, settle_sum, settle_n, sigma_settle, drift,
                           window_s, end_offset_s)
    shape = np.broadcast(p, diff).shape
    p, diff, v1 = (np.broadcast_to(x, shape) for x in (p, diff, v1))
    z = _ppf(np.clip(p, 1e-12, 1 - 1e-12), cdf, nu)
    with np.errstate(divide="ignore", invalid="ignore"):
        s2 = (diff ** 2 / z ** 2 - sigma_settle ** 2) / v1

    reason = np.full(shape, OK, dtype="int8")
    bad = np.zeros(shape, dtype=bool)
    for code, cond in (
        (P_RANGE, ~((p >= p_min) & (p <= p_max))),
        (SPREAD, np.broadcast_to(np.asarray(spread, dtype="float64") > max_spread, shape)
         if spread is not None else np.zeros(shape, dtype=bool)),
        (NEAR_HALF, np.abs(z) < min_abs_z),
        (SIGN, np.sign(diff) != np.sign(p - 0.5)),
        (NO_VARIANCE, ~(v1 > 0)),
        (SETTLE_NOISE, ~(s2 > 0)),
    ):
        new = cond & ~bad
        reason[new] = code
        bad |= new
    sigma = np.where(bad, np.nan, np.sqrt(np.where(bad, 1.0, s2)))
    if not shape:
        return float(sigma), int(reason)
    return sigma, reason
