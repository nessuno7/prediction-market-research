"""Pair markets across venues, with Polymarket as the hub.

Every smaller venue tells us which Polymarket market it copies, so matching starts there:

    Limitless    metadata.externalSlug          -> Polymarket market slug
    Myriad       externalSources[].externalMarketId (providerName "polymarket") -> Gamma market id
    Predict.fun  polymarketConditionIds          -> Polymarket conditionId
                 category slug == Polymarket event slug (recurring and sports events)

When a venue publishes nothing, up/down markets are matched by fields (asset, start, end), because
Polymarket's 5- and 15-minute slugs are built from them: "{asset}-updown-{N}m-{start_epoch_s}".
On request (match_market(..., search=True)) any other unlinked market is looked up by its title with
Polymarket's search (method "title_search"). Titles on these venues follow templates ("Will X win the
2026 MLS Cup?"), so word overlap alone would pair X with Y; a hit is kept only if, after filler words,
the two titles differ by at most one word and never by a number, and no other hit is as close.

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
from kbt.xvenue.http import HTTPError, url
from kbt.xvenue.models import Market

SHORT_S = 86_400              # markets up to a day long must match start and end exactly ...
WINDOW_TOL_S = 60             # ... within this many seconds
LONG_CLOSE_TOL_S = 2 * 86_400 # longer markets: end dates within two days

_FILE_HOSTS = ("amazonaws.com", "cloudfront.net", "static.", "cdn.", "imgur", "googleusercontent")
RULES_SAME = 0.9             # rules-text similarity counted as "the same rules"
_FILLER = {"will", "the", "a", "an", "of", "in", "to", "be", "by", "on", "at", "for", "and", "or", "win", "wins",
           "who", "what", "which", "vs", "v"}
PRICE_FEEDS = ("chainlink", "pyth", "binance", "coinbase", "cfbenchmarks")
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


def clean_rules(s):
    """Rules text without HTML, entities or extra spaces, lower case."""
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = s.replace("&quot;", '"').replace("&amp;", "&").replace("&#39;", "'").replace("&nbsp;", " ")
    return re.sub(r"\s+", " ", s).strip().lower()


def rules_similarity(a, b):
    """0..1 similarity of two markets' rules text, and whether every number in them is the same."""
    import difflib

    ra, rb = clean_rules(a.rules)[:2000], clean_rules(b.rules)[:2000]
    if not ra or not rb:
        return None, None
    nums = lambda s: sorted(re.findall(r"\d+(?:[.,]\d+)?", s))
    if ra == rb:
        return 1.0, True
    # compare words, not characters: far faster and just as telling for rules text
    sm = difflib.SequenceMatcher(None, ra.split(), rb.split())
    if sm.real_quick_ratio() < 0.5 or sm.quick_ratio() < 0.5:
        return sm.quick_ratio(), nums(ra) == nums(rb)
    return sm.ratio(), nums(ra) == nums(rb)


def _jaccard(a, b):
    wa, wb = set(norm(a).split()), set(norm(b).split())
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def title_similarity(a, b):
    """Jaccard overlap of the words in two titles (0..1); a Polymarket market's question counts too."""
    return max(_jaccard(ta, tb) for ta in _titles(a) for tb in _titles(b))


def _titles(m):
    out = [m.title]
    q = (m.raw or {}).get("question")
    if q and q != m.title:
        out.append(q)
    return out


def source_key(m):
    """{'provider', 'stream', 'feed_id'} describing the price source, as far as the venue says."""
    out = {"provider": None, "stream": None, "feed_id": None}
    rs = (m.resolution_source or "").strip()
    if "data.chain.link/streams/" not in rs:
        hit = re.search(r"https?://data\.chain\.link/streams/[A-Za-z0-9\-]+", m.rules or "")
        if hit:
            rs = hit.group(0)
    rules = clean_rules(m.rules)
    pyth = re.search(r"pythdata\.app/explore/([A-Za-z0-9.\-/_]+)", rs + " " + (m.rules or ""))
    if "data.chain.link/streams/" in rs:
        out["provider"] = "chainlink"
        out["stream"] = rs.split("data.chain.link/streams/")[1].split("?")[0].strip("/").lower()
    elif pyth:
        out.update(provider="pyth", stream="pyth:" + pyth.group(1).strip("/.").lower())
    elif "binance" in rules and ("candle" in rules or "binance" in rs.lower()):
        pair = re.search(r"\b([a-z0-9]{2,10}) ?/ ?(usdt|usdc|usd)\b", rules)
        out.update(provider="binance", stream=f"binance:{pair.group(1)}{pair.group(2)}" if pair else None)
    elif rs.startswith("chainlink:"):                 # Predict.fun: chainlink:SYMBOL:feedId
        _, sym, fid = (rs.split(":") + [None, None])[:3]
        out.update(provider="chainlink", feed_id=(fid or "").lower() or None)
    elif rs.startswith("http"):
        out["provider"] = re.sub(r"^https?://(www\.)?", "", rs).split("/")[0].lower()
    elif rs:
        out["provider"] = rs.lower()
    if not out["provider"] or out["provider"] in ("chainlink", "pyth-pro", "pyth", "predict_dot_fun"):
        for u in re.finditer(r"https?://(?:www\.)?([a-z0-9.\-]+\.[a-z]{2,})(/[^\s\"'<>)]*)?", (m.rules or "").lower()):
            host, path_ = u.group(1), u.group(2) or ""
            if any(x in host for x in _FILE_HOSTS) or path_.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
                continue
            if not out["stream"] and not out["provider"]:
                out["provider"] = host
            break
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


def _price_market(a, b):
    """True if either side settles on a price feed (then times must match to the minute)."""
    return any(source_key(m)["provider"] in PRICE_FEEDS for m in (a, b)) or is_updown(a) or is_updown(b)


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
            if d_close > WINDOW_TOL_S and _price_market(pm, other):
                checks["window"] = False
                issues.append(f"end differs by {d_close:.0f} s")
            elif d_close > WINDOW_TOL_S:
                # events (games, weather days): venues list different close times for the same event
                checks["window"] = None
                issues.append(f"listed end differs by {d_close / 3600:.1f} h: check the event date in the rules")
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

    names = {norm(x) for x in pm.outcomes} - {"yes", "no", "up", "down"}
    named_outcomes = checks["outcomes"] is True and len(names) >= 2

    # price source (or, for event markets, the named official source)
    sa, sb = source_key(pm), source_key(other)
    if sa["stream"] and sb["stream"]:
        checks["source"] = sa["stream"] == sb["stream"]
    elif sa["feed_id"] and sb["feed_id"]:
        checks["source"] = sa["feed_id"] == sb["feed_id"]
    elif sa["provider"] and sb["provider"] and sa["provider"] != sb["provider"]:
        checks["source"] = False
    elif sa["provider"] and sa["provider"] == sb["provider"] and sa["provider"] not in PRICE_FEEDS:
        checks["source"] = True
    else:
        checks["source"] = None
    if checks["source"] is None and named_outcomes and not _price_market(pm, other):
        # linked market whose answers are the same named teams/players: both settle on that event's result
        checks["source"] = True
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

    # identical rules text (every number included) means the same question, reference times and source
    sim, same_nums = rules_similarity(pm, other)
    checks["rules_text"] = None if sim is None else bool(sim >= RULES_SAME and same_nums)
    if checks["rules_text"] and checks.get("outcomes") is None and len(pm.outcomes) == len(other.outcomes) == 2:
        checks["outcomes"] = True       # e.g. "HOU"/"LAC" vs "Rockets"/"Clippers": same rules, same order
        issues = [i for i in issues if not i.startswith("outcomes ")] + ["outcome names differ; aligned by position"]
    if checks["rules_text"]:
        for k in ("window", "source", "averaging", "tie_rule"):
            if k in checks and checks[k] is None:
                checks[k] = True
        issues = [i for i in issues if "listed start" not in i and "listed end" not in i]

    if checks.get("window") is False or checks.get("outcomes") is False:
        relation = "mismatch"
    elif any(checks.get(k) is False for k in ("source", "averaging", "tie_rule")):
        relation = "different_resolution"
    elif all(v is True for k, v in checks.items() if k != "rules_text"):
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

    def event_markets_by_id(self, event_id):
        def load():
            ev = polymarket.get_event_by_id(event_id)
            return [polymarket.parse_market(m, ev) for m in ev.get("markets") or [] if m.get("conditionId")]
        return self._get(("event_id", event_id), load) or []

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
    """The market inside a Polymarket event that corresponds to `other`: by answer label, then by
    outcome names (main moneyline first), then by the most similar rules text."""
    if len(pm_markets) == 1:
        return pm_markets[0]
    label = norm(other.raw.get("title") if other.venue == "predictfun" else other.title)
    for m in pm_markets:
        if label and label in (norm(m.raw.get("groupItemTitle")), norm(m.raw.get("question")), norm(m.title)):
            return m
    part = re.search(r"\b(map|game|set|round)\s*(\d+)\b", (other.title or "").lower())
    if part:
        tag = f"{part.group(1)} {part.group(2)}"
        pm_markets = [m for m in pm_markets if tag in norm(m.raw.get("question") or m.title)]
    else:
        pm_markets = [m for m in pm_markets
                      if not re.search(r"\b(map|game|set|round) \d+\b", norm(m.raw.get("question") or m.title))]
    if not pm_markets:
        return None
    names = {norm(o) for o in other.outcomes} - {"yes", "no", "up", "down"}
    if names:
        hits = [m for m in pm_markets if {norm(o) for o in m.outcomes} == names]
        hits.sort(key=lambda m: m.raw.get("sportsMarketType") != "moneyline")
        if hits:
            return hits[0]
    scored = [(rules_similarity(m, other)[0] or 0, i) for i, m in enumerate(pm_markets)]
    best, i = max(scored) if scored else (0, None)
    return pm_markets[i] if best >= RULES_SAME else None


def find_polymarket(other, resolver=None):
    """(Polymarket Market, method) for a market on another venue, or (None, None)."""
    r = resolver or Resolver()
    ext = other.external or {}
    if other.venue == "limitless" and ext.get("polymarket"):
        pm = r.by_slug(ext["polymarket"])
        if pm:
            return pm, "published_link"
    if other.venue == "limitless" and ext.get("polymarket_event"):
        pm = _pick_in_event(r.event_markets_by_id(ext["polymarket_event"]), other)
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


def _content(text):
    return {w for w in norm(text).split() if w not in _FILLER}


def title_distance(pm, other):
    """Smallest number of differing content words between any title/question of the two markets,
    or None if a number differs."""
    best = None
    for ta in _titles(pm):
        for tb in _titles(other):
            diff = _content(ta) ^ _content(tb)
            if any(re.fullmatch(r"\d+(?:[.,]\d+)?", w) for w in diff):
                continue
            best = len(diff) if best is None else min(best, len(diff))
    return best


def search_polymarket(other, resolver=None):
    """Open Polymarket market whose title matches `other`'s (Gamma public search), or None."""
    r = resolver or Resolver()

    def load():
        js = polymarket._c().get(f"{url('polymarket_gamma')}/public-search",
                                 {"q": (other.title or "")[:200], "limit_per_type": 5})
        return [ev["slug"] for ev in js.get("events") or [] if ev.get("slug") and not ev.get("closed")]

    cands = [m for slug in r._get(("search", other.title), load) or [] for m in r.event_markets(slug)
             if m.status != "closed"]
    scored = sorted((d, i) for i, m in enumerate(cands) if (d := title_distance(m, other)) is not None and d <= 1)
    if not scored or (len(scored) > 1 and scored[1][0] == scored[0][0]):
        return None                               # nothing close enough, or two equally close: ambiguous
    return cands[scored[0][1]]


def match_market(other, resolver=None, search=False):
    """Pair for one non-Polymarket market, or None if no Polymarket counterpart was found.
    search=True falls back to a title search when the venue publishes no link."""
    pm, method = find_polymarket(other, resolver)
    if pm is None and search:
        pm, method = search_polymarket(other, resolver), "title_search"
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
