"""Normalized records shared by every venue adapter."""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class Market:
    """One binary market (the tradable unit) on one venue.

    market_id   the key the venue's REST routes take (Polymarket: conditionId, Limitless: slug,
                Myriad: "id:networkId", Kalshi: ticker, Predict.fun: integer id as str)
    series      recurring-market key when the venue has one (Polymarket series slug, Limitless
                stableSlug, Kalshi series_ticker, Predict.fun seriesSlug), else None
    fee         venue-specific fee parameters, read from the API (see kbt.xvenue.fees)
    external    links the venue itself publishes to the same market elsewhere,
                e.g. {"polymarket": "btc-updown-15m-1796356800"}
    """
    venue: str
    market_id: str
    title: str
    slug: Optional[str] = None
    condition_id: Optional[str] = None
    parent_id: Optional[str] = None
    parent_title: Optional[str] = None
    series: Optional[str] = None
    outcomes: List[str] = field(default_factory=list)
    token_ids: List[str] = field(default_factory=list)
    open_ts_ms: Optional[int] = None
    close_ts_ms: Optional[int] = None
    status: Optional[str] = None
    resolution_source: Optional[str] = None
    rules: Optional[str] = None
    fee: Dict[str, Any] = field(default_factory=dict)
    external: Dict[str, str] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    def to_row(self):
        """Flat dict without the raw payload, for DataFrames."""
        d = asdict(self)
        d.pop("raw")
        return d


@dataclass
class Trade:
    """One fill, seen from the taker's side.

    side        'buy' or 'sell' of the outcome token by the taker (None if the venue doesn't say)
    price       price of that outcome token in $ (0..1)
    size        shares (= contracts) filled
    fee         fee the venue reports for this fill in $, None when not reported
    fee_est     fee from the venue's published taker formula, in $
    """
    venue: str
    market_id: str
    ts_ms: int
    outcome: int
    side: Optional[str]
    price: float
    size: float
    fee: Optional[float] = None
    fee_est: Optional[float] = None
    trade_id: Optional[str] = None
    tx_hash: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def notional(self):
        return self.price * self.size

    def to_row(self):
        d = asdict(self)
        d.pop("raw")
        d["notional"] = self.notional
        return d


@dataclass
class Book:
    """Order book for one outcome token. bids best (highest) first, asks best (lowest) first.

    Levels are (price in $, size in shares).
    """
    venue: str
    market_id: str
    outcome: int
    bids: List[Tuple[float, float]]
    asks: List[Tuple[float, float]]
    ts_ms: Optional[int] = None

    @property
    def best_bid(self):
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self):
        return self.asks[0][0] if self.asks else None


def sort_levels(bids, asks):
    bids = sorted(((float(p), float(s)) for p, s in bids if float(s) > 0), key=lambda x: -x[0])
    asks = sorted(((float(p), float(s)) for p, s in asks if float(s) > 0), key=lambda x: x[0])
    return bids, asks


def flip_levels(bids, asks):
    """Book of the complementary outcome: buying NO at q = selling YES at 1 - q."""
    return [(round(1 - p, 10), s) for p, s in asks], [(round(1 - p, 10), s) for p, s in bids]


def iso_to_ms(s):
    """ISO-8601 string (with Z or offset) to epoch ms; None passes through."""
    if s in (None, ""):
        return None
    s = str(s).replace("Z", "+00:00")
    if "." in s:   # Python 3.10 fromisoformat wants exactly 3 or 6 fractional digits
        head, rest = s.split(".", 1)
        frac, tz = rest, ""
        for sep in ("+", "-"):
            if sep in rest:
                frac, tz = rest.split(sep, 1)
                tz = sep + tz
                break
        s = f"{head}.{(frac + '000000')[:6]}{tz}"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)
