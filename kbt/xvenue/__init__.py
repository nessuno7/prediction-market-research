"""Cross-venue market data for prediction-market arbitrage.

One module per venue, all with the same functions and the same normalized records:

    from kbt.xvenue import polymarket, limitless, myriad, kalshi, predictfun

    m = polymarket.get_market("btc-updown-15m-1796356800")   # -> Market
    for t in polymarket.iter_trades(m, max_pages=1): ...      # -> Trade, newest first
    book = polymarket.get_book(m, outcome=0)                  # -> Book

Every Trade carries `fee` (what the venue reports it charged, or None when the API does not say)
and `fee_est` (the venue's published taker formula applied to that fill). Only Myriad reports
fees per trade; for the others `fee_est` is the number to use.

Outcome index 0 is always the YES / Up side and 1 the NO / Down side.
"""
from kbt.xvenue.models import Book, Market, Trade

VENUES = ("polymarket", "limitless", "myriad", "kalshi", "predictfun")


def venue_module(name):
    """The adapter module for a venue name, e.g. venue_module("limitless")."""
    import importlib

    if name not in VENUES:
        raise ValueError(f"unknown venue {name!r}; expected one of {VENUES}")
    return importlib.import_module(f"kbt.xvenue.{name}")


__all__ = ["Book", "Market", "Trade", "VENUES", "venue_module"]
