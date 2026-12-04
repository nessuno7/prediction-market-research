"""Taker fee formulas per venue, in $ for one fill of `shares` at `price` (price of the token traded).

Makers pay 0 on every venue here. Parameters come from each market's own API record (Market.fee),
so a rate change on the venue flows through without editing this file.

    Polymarket   shares * rate * (p * (1 - p)) ** exponent        rate from market.feeSchedule
                 rounded to 5 decimals, minimum 0.00001 when > 0
    Limitless    rate * (1 - p) * shares * p                       new-venue markets (metadata.fee);
                 legacy CLOB/AMM fees are not formula-based -> None
    Myriad       taker_fee_bps_array[cent] / 1e4 * shares * p     (the array is the venue's own
                 1.5% * min(p, 1 - p) / 0.5 curve, one entry per cent); Myriad also reports the fee
    Kalshi       kbt.fees.taker_fee (0.07 * C * P * (1 - P), rounded up per order) * fee_multiplier
    Predict.fun  fee_bps / 1e4 * min(p, 1 - p) * shares
"""
import math


def polymarket(shares, price, fee):
    """fee = Market.fee for a Polymarket market: {"enabled", "rate", "exponent", "taker_only"}."""
    if not fee.get("enabled"):
        return 0.0
    if fee.get("rate") is None:
        return None          # fees on but no feeSchedule in the record
    if fee["rate"] == 0:
        return 0.0
    raw = shares * fee["rate"] * (price * (1 - price)) ** fee.get("exponent", 1)
    if raw <= 0:
        return 0.0
    return max(round(raw, 5), 0.00001)


def limitless(shares, price, fee):
    """fee = Market.fee for a Limitless market: {"model": "new"|"legacy"|"none", "rate"}."""
    model = fee.get("model")
    if model == "none":
        return 0.0
    if model != "new":
        return None          # legacy fee has no published formula; read it from your own fills
    return fee["rate"] * (1 - price) * shares * price


def myriad(shares, price, fee):
    """fee = Market.fee for a Myriad market: {"taker_bps_array"} or {"taker_bps"} (AMM)."""
    arr = fee.get("taker_bps_array")
    if arr:
        i = min(max(int(round(price * 100)) - 1, 0), len(arr) - 1)
        bps = arr[i]
    else:
        bps = fee.get("taker_bps") or 0
    return bps / 1e4 * shares * price


def kalshi(shares, price, fee):
    """fee = Market.fee for a Kalshi market: {"multiplier"}. Uses config.yaml `fees` (kbt.fees)."""
    from kbt import fees as kfees
    from kbt.xvenue.http import cfg

    return kfees.taker_fee(shares, price, cfg().fees) * fee.get("multiplier", 1.0)


def predictfun(shares, price, fee):
    """fee = Market.fee for a Predict.fun market: {"taker_bps"}."""
    return fee["taker_bps"] / 1e4 * min(price, 1 - price) * shares


def taker_fee(venue, shares, price, fee):
    """Dispatch by venue name. Returns None when the fee can't be computed from public data."""
    fn = {"polymarket": polymarket, "limitless": limitless, "myriad": myriad,
          "kalshi": kalshi, "predictfun": predictfun}[venue]
    if shares <= 0 or not (0 <= price <= 1) or math.isnan(price):
        return 0.0
    return fn(shares, price, fee)
