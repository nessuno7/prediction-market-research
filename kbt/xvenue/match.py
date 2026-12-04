"""Pair markets across venues, with Polymarket as the hub.

Every smaller venue tells us which Polymarket market it copies, so matching starts there:

    Limitless    metadata.externalSlug          -> Polymarket market slug
    Myriad       externalSources[].externalMarketId (providerName "polymarket") -> Gamma market id
    Predict.fun  polymarketConditionIds          -> Polymarket conditionId
                 category slug == Polymarket event slug (recurring and sports events)

When a venue publishes nothing, up/down markets are matched by fields (asset, start, end), because
Polymarket's 5- and 15-minute slugs are built from them: "{asset}-updown-{N}m-{start_epoch_s}".

A link only says the venues think the markets are the same. compare() then checks what decides the
payout: the time window, which outcome is Yes/Up, the price source, whether the source is averaged
(TWAP) and what happens on a tie. The result is one of

    equivalent           every check passed
    unverified           nothing contradicts, but at least one check couldn't be made
    different_resolution same question and window, but source, averaging or tie rule differ
    mismatch             windows differ, or outcomes can't be aligned

Two markets on other venues that link to the same Polymarket market are paired through it (cross_pairs).
"""
import itertools
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from kbt.xvenue import polymarket
from kbt.xvenue.http import HTTPError
from kbt.xvenue.models import Market

SHORT_S = 86_400              # markets up to a day long must match start and end exactly ...
WINDOW_TOL_S = 60             # ... within this many seconds
LONG_CLOSE_TOL_S = 2 * 86_400 # longer markets: end dates within two days

_PROVIDER_FAMILIES = ("chainlink", "pyth", "binance", "coinbase", "cfbenchmarks", "uma")
_ASSET_ALIASES = {"bitcoin": "btc", "ethereum": "eth", "solana": "sol", "dogecoin": "doge", "ripple": "xrp"}


@dataclass
class Pair:
    pm: Market
    other: Market
    method: str                       # published_link | event_slug | updown_fields
    relation: str = "unverified"
    flip: bool = False                # True: other's outcome 0 is Polymarket's outcome 1
    checks: Dict[str, Optional[bool]] = field(default_factory=dict)
    issues: List[str] = field(default_factory=list)

    def to_row(self):
        return {"pm_market": self.pm.market_id, "pm_slug": self.pm.slug, "pm_title": self.pm.title,
                "venue": self.other.venue, "market": self.other.market_id, "title": self.other.title,
                "method": self.method, "relation": self.relation, "flip": self.flip,
                "open_ts_ms": self.pm.open_ts_ms, "close_ts_ms": self.pm.close_ts_ms,
                **{f"check_{k}": v for k, v in self.checks.items()}, "issues": "; ".join(self.issues)}


# ---------- what decides the payout ----------

def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def title_similarity(a, b):
    """Jaccard overlap of the words in two titles (0..1)."""
    wa, wb = set(norm(a.title).split()), set(norm(b.title).split())
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def source_key(m):
    """{'provider', 'stream', 'feed_id'} describing the price source, as far as the venue says."""
    out = {"provider": None, "stream": None, "feed_id": None}
    rs = (m.resolution_source or "").strip()
    if "data.chain.link/streams/" not in rs:
        hit = re.search(r"https?://data\.chain\.link/streams/[A-Za-z0-9\-]+", m.rules or "")
        if hit:
            rs = hit.group(0)
    if "data.chain.link/streams/" in rs:
        out["provider"] = "chainlink"
        out["stream"] = rs.split("data.chain.link/streams/")[1].split("?")[0].strip("/").lower()
    elif rs.startswith("chainlink:"):                 # Predict.fun: chainlink:SYMBOL:feedId
        _, sym, fid = (rs.split(":") + [None, None])[:3]
        out.update(provider="chainlink", feed_id=(fid or "").lower() or None)
    elif rs.startswith("http"):
        out["provider"] = re.sub(r"^https?://(www\.)?", "", rs).split("/")[0].lower()
    elif rs:
        out["provider"] = rs.lower()
    if m.venue == "limitless":
        fid = (m.raw.get("priceOracleMetadata") or {}).get("chainlinkFeedId")
        out["feed_id"] = (fid or "").lower() or out["feed_id"]
    if out["provider"]:
        out["provider"] = next((f for f in _PROVIDER_FAMILIES if f in out["provider"]), out["provider"])
    return out


def is_twap(m):
    """True if the rules settle on a time-weighted average, False if they name a plain price, None if silent."""
    r = (m.rules or "").lower()
    if "twap" in r or "time-weighted" in r or "time weighted" in r:
        return True
    if "price" in r and ("chainlink" in r or "data stream" in r):
        return False
    return None


def tie_rule(m):
    """What an unchanged price resolves to in an up/down market: 'up', 'down', 'split' or None."""
    r = re.sub(r"\s+", " ", (m.rules or "").lower())
    if "exactly equal" in r and ("50-50" in r or "50/50" in r):
        return "split"
    if "greater than or equal" in r or "at least" in r:
        return "up"
    if "greater than" in r:
        return "down"
    return None


def first_outcome_is_yes(m):
    o = norm(m.outcomes[0]) if m.outcomes else ""
    if o in ("yes", "up"):
        return True
    if o in ("no", "down"):
        return False
    return None


def compare(pm, other):
    """Checks that the two markets pay out on the same thing. Returns (relation, flip, checks, issues)."""
    checks, issues, flip = {}, [], False

    # time window
    if None in (pm.close_ts_ms, other.close_ts_ms):
        checks["window"] = None
    else:
        dur = (pm.close_ts_ms - pm.open_ts_ms) / 1000 if pm.open_ts_ms else None
        d_close = abs(pm.close_ts_ms - other.close_ts_ms) / 1000
        if dur is not None and dur <= SHORT_S:
            d_open = abs(pm.open_ts_ms - (other.open_ts_ms or 0)) / 1000
            if d_close > WINDOW_TOL_S:
                checks["window"] = False
                issues.append(f"end differs by {d_close:.0f} s")
            elif d_open > WINDOW_TOL_S:
                # some venues list a creation time as the start; the reference price time is in the rules
                checks["window"] = None
                issues.append(f"listed start differs by {d_open / 3600:.1f} h: check each side's reference price time")
            else:
                checks["window"] = True
        elif d_close <= LONG_CLOSE_TOL_S:
            checks["window"] = True
        elif title_similarity(pm, other) >= 0.6:
            # long-dated markets: listed end dates are loose; the deadline that counts is in the question
            checks["window"] = None
            issues.append(f"listed end dates differ by {d_close / 86400:.0f} days: check the deadline in the rules")
        else:
            checks["window"] = False
            issues.append(f"end dates differ by {d_close / 86400:.0f} days")

    # outcome orientation
    a, b = first_outcome_is_yes(pm), first_outcome_is_yes(other)
    if a is None or b is None:
        same_names = [norm(x) for x in pm.outcomes] == [norm(x) for x in other.outcomes]
        swapped = [norm(x) for x in pm.outcomes] == [norm(x) for x in reversed(other.outcomes)]
        checks["outcomes"] = True if same_names or swapped else None
        flip = bool(swapped and not same_names)
        if checks["outcomes"] is None:
            issues.append(f"outcomes {pm.outcomes} vs {other.outcomes}")
    else:
        checks["outcomes"] = True
        flip = a != b

    # price source
    sa, sb = source_key(pm), source_key(other)
    if sa["stream"] and sb["stream"]:
        checks["source"] = sa["stream"] == sb["stream"]
    elif sa["feed_id"] and sb["feed_id"]:
        checks["source"] = sa["feed_id"] == sb["feed_id"]
    elif sa["provider"] and sb["provider"] and sa["provider"] != sb["provider"]:
        checks["source"] = False
    else:
        checks["source"] = None
    if checks["source"] is False:
        issues.append(f"source {sa['stream'] or sa['feed_id'] or sa['provider']} vs "
                      f"{sb['stream'] or sb['feed_id'] or sb['provider']}")

    # averaging and ties only matter for up/down price markets
    if is_updown(pm) or is_updown(other):
        ta, tb = is_twap(pm), is_twap(other)
        checks["averaging"] = (ta == tb) if None not in (ta, tb) else None
        if checks["averaging"] is False:
            issues.append(f"{'TWAP' if ta else 'spot'} vs {'TWAP' if tb else 'spot'}")
        ra, rb = tie_rule(pm), tie_rule(other)
        checks["tie_rule"] = (ra == rb) if None not in (ra, rb) else None
        if checks["tie_rule"] is False:
            issues.append(f"tie resolves {ra} vs {rb}")

    if checks.get("window") is False or checks.get("outcomes") is False:
        relation = "mismatch"
    elif any(checks.get(k) is False for k in ("source", "averaging", "tie_rule")):
        relation = "different_resolution"
    elif all(v is True for v in checks.values()):
        relation = "equivalent"
    else:
        relation = "unverified"
    return relation, flip, checks, issues


# ---------- up/down fields ----------

def is_updown(m):
    return "up or down" in (m.title or "").lower() or "updown" in (m.slug or "") or "up-or-down" in (m.slug or "")


def updown_asset(m):
    """Lower-case asset symbol of an up/down market (btc, eth, spy, ...), or None."""
    if not is_updown(m):
        return None
    if m.venue == "limitless":
        t = (m.raw.get("priceOracleMetadata") or {}).get("ticker")
        if t:
            return t.lower()
    if m.venue == "predictfun":
        sym = (((m.raw.get("_category") or {}).get("variantDetails") or {}).get("upDown") or {}).get("priceFeedSymbol")
        if sym:
            return re.sub(r"(usdt|usd)$", "", sym.lower())
    head = (m.slug or "").split("-")[0].lower()
    if head:
        return _ASSET_ALIASES.get(head, head)
    word = norm(m.title).split(" ")[0]
    return _ASSET_ALIASES.get(word, word) or None


def polymarket_updown_slug(asset, open_ts_ms, close_ts_ms):
    """Polymarket's slug for an up/down window, for the lengths that use the epoch pattern (5m, 15m)."""
    minutes = (close_ts_ms - open_ts_ms) // 60_000
    if minutes not in (5, 15):
        return None
    return f"{asset}-updown-{minutes}m-{open_ts_ms // 1000}"


# ---------- resolving links to Polymarket ----------

class Resolver:
    """Looks up Polymarket markets by the references other venues publish, with a cache."""

    def __init__(self):
        self.cache = {}

    def _get(self, key, fn):
        if key not in self.cache:
            try:
                self.cache[key] = fn()
            except (HTTPError, KeyError, IndexError):
                self.cache[key] = None
        return self.cache[key]

    def by_slug(self, slug):
        return self._get(("slug", slug), lambda: polymarket.get_market(slug))

    def by_condition(self, cid):
        return self._get(("cid", cid), lambda: polymarket.get_market(cid))

    def by_gamma_id(self, gid):
        return self._get(("gid", gid), lambda: polymarket.get_market_by_gamma_id(gid))

    def event_markets(self, slug):
        def load():
            ev = polymarket.get_event(slug)
            return [polymarket.parse_market(m, ev) for m in ev.get("markets") or [] if m.get("conditionId")]
        return self._get(("event", slug), load) or []


def _pick_in_event(pm_markets, other):
    """The market inside a Polymarket event that corresponds to `other` (by answer label)."""
    if len(pm_markets) == 1:
        return pm_markets[0]
    label = norm(other.raw.get("title") if other.venue == "predictfun" else other.title)
    for m in pm_markets:
        if label and label in (norm(m.raw.get("groupItemTitle")), norm(m.raw.get("question")), norm(m.title)):
            return m
    return None


def find_polymarket(other, resolver=None):
    """(Polymarket Market, method) for a market on another venue, or (None, None)."""
    r = resolver or Resolver()
    ext = other.external or {}
    if other.venue == "limitless" and ext.get("polymarket"):
        pm = r.by_slug(ext["polymarket"])
        if pm:
            return pm, "published_link"
    if other.venue == "myriad" and ext.get("polymarket"):
        pm = r.by_gamma_id(ext["polymarket"])
        if pm:
            return pm, "published_link"
    if other.venue == "predictfun":
        if ext.get("polymarket_condition"):
            pm = r.by_condition(ext["polymarket_condition"])
            if pm:
                return pm, "published_link"
        if other.parent_id:
            pm = _pick_in_event(r.event_markets(other.parent_id), other)
            if pm:
                return pm, "event_slug"
    asset = updown_asset(other)
    if asset and other.open_ts_ms and other.close_ts_ms:
        slug = polymarket_updown_slug(asset, other.open_ts_ms, other.close_ts_ms)
        pm = r.by_slug(slug) if slug else None
        if pm:
            return pm, "updown_fields"
    return None, None


def match_market(other, resolver=None):
    """Pair for one non-Polymarket market, or None if no Polymarket counterpart was found."""
    pm, method = find_polymarket(other, resolver)
    if pm is None:
        return None
    relation, flip, checks, issues = compare(pm, other)
    return Pair(pm, other, method, relation, flip, checks, issues)


def match_markets(markets, resolver=None):
    """Pairs for every market that has a Polymarket counterpart (Polymarket markets are skipped)."""
    r = resolver or Resolver()
    out = []
    for m in markets:
        if m.venue == "polymarket":
            continue
        p = match_market(m, r)
        if p:
            out.append(p)
    return out


def cross_pairs(pairs):
    """Non-Polymarket pairs that share a Polymarket market: [(pair_a, pair_b), ...]."""
    by_pm = {}
    for p in pairs:
        by_pm.setdefault(p.pm.market_id, []).append(p)
    return [(a, b) for ps in by_pm.values() for a, b in itertools.combinations(ps, 2)
            if a.other.venue != b.other.venue]


def pairs_frame(pairs):
    import pandas as pd

    return pd.DataFrame([p.to_row() for p in pairs])
