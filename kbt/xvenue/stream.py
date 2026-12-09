"""WebSocket recorder for recurring crypto up/down pairs (XVENUE_PLAN.md, phase 1).

    python -m kbt.xvenue.stream                   # run until Ctrl+C
    python -m kbt.xvenue.stream --duration 600    # ten minutes
    python -m kbt.xvenue.stream --predictfun      # also the risky Predict.fun group (off by default:
                                                  # it settles on a different oracle, so its gaps aren't arbitrage)

Groups (config.yaml xvenue.stream):
    A-crypto      tier A: Limitless crypto series (BTC/ETH 5m and 15m; BTC/ETH/SOL/XRP/DOGE/BNB hourly and
                  daily) against Polymarket. Same Chainlink 60 s TWAP stream on both.
    risky-crypto  Predict.fun BTC/ETH/BNB 5m against Polymarket and against Limitless. Predict.fun settles on
                  Chainlink spot, the others on the TWAP: the two can settle opposite ways when the price ends
                  near the start. Always reported apart from tier A.

Markets that resolve the same question are grouped by their Polymarket market ("group key" = Polymarket
conditionId). Every two venues in a group form a pair: Polymarket-Limitless (A-crypto), Polymarket-
Predict.fun and Limitless-Predict.fun (risky-crypto).

Feeds (no polling):
    Polymarket   wss://ws-subscriptions-clob.polymarket.com/ws/market   `book` snapshot + `price_change`
                 deltas per token, `last_trade_price` (public trades). Text PING every 10 s.
    Limitless    Socket.IO wss://ws.limitless.exchange /markets          `orderbookUpdate` = whole book on
                 every change; `oraclePriceData` (the price feed the market settles on).
    Predict.fun  wss://ws.predict.fun/ws (x-api-key)                     predictOrderbook/{id} = whole book
                 on every change; heartbeat echo every 15 s.
New markets are found from the clock: 5m/15m slugs follow fixed patterns on all three venues
("btc-up-or-down-5-min-{start}", "btc-updown-5m-{start}"); hourly/daily Limitless markets through their
stable slug and a full relisting every relist_s. A market is watched from pre_open_s before it opens
until post_close_s after it closes.

What is stored (data/xvenue/stream/, git-ignored), all in YES terms of each venue's own outcome 0 (the NO
book is the mirror: NO ask = 1 - YES bid; checked on Polymarket, where both are published):
    pairs.csv                   one row per (group, venue) member: ids, tokens, flip vs Polymarket, group,
                                window, created times, fees
    <UTC date>/books.csv.gz     top `levels` bids and asks of a market, written only when one of them changes
    <UTC date>/trades.csv.gz    Polymarket public trades (both tokens; outcome says which)
    <UTC date>/opps.csv.gz      opportunities where buying YES on one venue and NO on the other costs less
                                than $1 after taker fees on both legs (walked through the stored depth):
                                one row when it opens, one per change of prices/size, one (shares 0) at close
    <UTC date>/oracle.csv.gz    Limitless oracle price ticks per market
    <UTC date>/events.csv.gz    connects, disconnects, subscriptions, markets added and dropped
"""
import argparse
import asyncio
import csv
import gzip
import heapq
import itertools
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from kbt.xvenue import fees, limitless, match, polymarket, predictfun, survey
from kbt.xvenue.http import cfg, xcfg
from kbt.xvenue.models import iso_to_ms

PM_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
LIM_WS = "wss://ws.limitless.exchange"
PF_WS = "wss://ws.predict.fun/ws"

GROUP_A = "A-crypto"
GROUP_RISKY = "risky-crypto"

PAIR_COLS = ["member_id", "group_key", "group", "first_seen_ms", "venue", "market", "slug", "series", "flip",
             "relation", "pm_market", "pm_slug", "pm_token_0", "pm_token_1", "open_ms", "close_ms", "created_ms",
             "fee", "issues"]
OPP_COLS = ["recv_ms", "group_key", "pair", "group", "buy_yes_on", "buy_no_on", "unit_edge", "shares", "profit",
            "cost", "yes_px", "no_px", "age_yes_ms", "age_no_ms"]
TRADE_COLS = ["recv_ms", "venue_ts_ms", "venue", "market_id", "outcome", "side", "price", "size", "fee_rate_bps",
              "tx_hash"]
ORACLE_COLS = ["recv_ms", "venue_ts_ms", "venue", "market_id", "source", "value"]
EVENT_COLS = ["recv_ms", "venue", "event", "detail"]
PAPER_BASE = ["recv_ms", "open_ms", "close_ms", "duration_s", "series", "group_key", "market_close_ms", "buy_yes_on",
              "buy_no_on", "open_edge", "open_shares", "open_cost", "open_profit", "open_yes_px", "open_no_px",
              "max_profit", "updates"]


def paper_cols(delays):
    return PAPER_BASE + [f"d{d:g}_{x}" for d in delays for x in ("filled", "shares", "cost", "profit", "edge")]


def scfg():
    return xcfg().stream


def now_ms():
    return int(time.time() * 1000)


def utc_date(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def book_cols(levels):
    cols = ["recv_ms", "venue_ts_ms", "venue", "market_id", "seq"]
    for side in ("bid", "ask"):
        for i in range(1, levels + 1):
            cols += [f"{side}_px_{i}", f"{side}_sz_{i}"]
    return cols


# ---------- local books ----------

class LocalBook:
    """One market's YES book (venue outcome 0): price -> size per side."""

    def __init__(self, venue, market_id):
        self.venue, self.market_id = venue, market_id
        self.bids: Dict[float, float] = {}
        self.asks: Dict[float, float] = {}
        self.recv_ms = None
        self.venue_ts_ms = None
        self.seq = None
        self.last_top = None
        self.dirty = True              # False: nothing that could move the top levels changed since last_top

    def replace(self, bids, asks, recv_ms, venue_ts_ms=None, seq=None):
        self.bids = {float(p): float(s) for p, s in bids if float(s) > 0}
        self.asks = {float(p): float(s) for p, s in asks if float(s) > 0}
        self.dirty = True
        self._stamp(recv_ms, venue_ts_ms, seq)

    def set_level(self, side, price, size, recv_ms, venue_ts_ms=None, seq=None):
        book = self.bids if side == "bid" else self.asks
        price, size = float(price), float(size)
        if size > 0:
            book[price] = size
        else:
            book.pop(price, None)
        if not self.dirty and self.last_top is not None:
            shown = self.last_top[0] if side == "bid" else self.last_top[1]
            n = self._n
            # a level strictly behind the last shown one, with the shown levels full, can't change the top
            deeper = len(shown) >= n and (price < shown[-1][0] if side == "bid" else price > shown[-1][0])
            self.dirty = not deeper
        else:
            self.dirty = True
        self._stamp(recv_ms, venue_ts_ms, seq)

    def _stamp(self, recv_ms, venue_ts_ms, seq):
        self.recv_ms = recv_ms
        self.venue_ts_ms = venue_ts_ms
        self.seq = seq

    _n = 0

    def top(self, n):
        """(bids best first, asks best first), n levels each, as tuples of (price, size)."""
        bids = tuple(heapq.nlargest(n, self.bids.items()))
        asks = tuple(heapq.nsmallest(n, self.asks.items()))
        return bids, asks

    def changed(self, n):
        """True (and remembers the new top) when the top n levels differ from the last call."""
        if not self.dirty and self.last_top is not None:
            return False
        self._n = n
        self.dirty = False
        t = self.top(n)
        if t == self.last_top:
            return False
        self.last_top = t
        return True

    def row(self, n):
        bids, asks = self.last_top or self.top(n)
        r = {"recv_ms": self.recv_ms, "venue_ts_ms": self.venue_ts_ms, "venue": self.venue,
             "market_id": self.market_id, "seq": self.seq}
        for side, lv in (("bid", bids), ("ask", asks)):
            for i in range(n):
                px, sz = lv[i] if i < len(lv) else (None, None)
                r[f"{side}_px_{i + 1}"] = px
                r[f"{side}_sz_{i + 1}"] = sz
        return r


def flip_top(bids, asks):
    """Top levels of the complementary outcome: its bids are 1 - our asks, its asks 1 - our bids."""
    return (tuple((round(1 - p, 10), s) for p, s in asks), tuple((round(1 - p, 10), s) for p, s in bids))


# ---------- the arbitrage check ----------

def unit_fee(venue, price, fee):
    """Taker fee per share for buying `price` on `venue` (None when it can't be computed)."""
    f = fees.taker_fee(venue, 1.0, price, fee)
    return None if f is None else float(f)


def walk(yes_asks, no_asks, fee_yes, fee_no):
    """Buy YES along yes_asks [(px, sz)] and NO along no_asks while one more share of both costs < $1 after
    fees. fee_yes / fee_no: price -> fee per share. Returns (first_unit_edge, shares, profit, cost)."""
    a = [list(x) for x in yes_asks]
    b = [list(x) for x in no_asks]
    first = None
    shares = profit = cost = 0.0
    while a and b:
        pa, pb = a[0][0], b[0][0]
        fa, fb = fee_yes(pa), fee_no(pb)
        if fa is None or fb is None:
            return None, 0.0, 0.0, 0.0
        unit = 1.0 - pa - pb - fa - fb
        if first is None:
            first = unit
        if unit <= 0:
            break
        q = min(a[0][1], b[0][1])
        shares += q
        profit += q * unit
        cost += q * (pa + pb + fa + fb)
        a[0][1] -= q
        b[0][1] -= q
        if a[0][1] <= 1e-9:
            a.pop(0)
        if b[0][1] <= 1e-9:
            b.pop(0)
    return first, shares, profit, cost


def check_pair(x, y):
    """x, y: (venue, top (bids, asks) in the group's common YES terms, fee dict). Both directions:
    buy YES on x + NO on y, and buy YES on y + NO on x. Returns [(yes_venue, no_venue, edge, shares,
    profit, cost, yes_px, no_px)] for the directions with a positive first-share edge."""
    out = []
    for (vy, (by, ay), fy), (vn, (bn, an), fn) in ((x, y), (y, x)):
        no_asks = tuple((round(1 - p, 10), s) for p, s in bn)          # NO asks on vn = 1 - its YES bids
        if not ay or not no_asks:
            continue
        edge, shares, profit, cost = walk(ay, no_asks, lambda p: unit_fee(vy, p, fy), lambda p: unit_fee(vn, p, fn))
        if edge is not None and edge > 0:
            out.append((vy, vn, edge, shares, profit, cost, ay[0][0], no_asks[0][0]))
    return out


# ---------- members and groups ----------

@dataclass
class Member:
    venue: str
    market: object               # models.Market
    group_key: str               # Polymarket conditionId
    flip: bool                   # True: this venue's outcome 0 is Polymarket's outcome 1
    relation: str = "equivalent"
    issues: List[str] = field(default_factory=list)
    pm: object = None            # the Polymarket Market of the group

    @property
    def key(self):
        return (self.venue, self.market.market_id)

    @property
    def member_id(self):
        return f"{self.venue}:{self.market.market_id}"

    @property
    def open_ms(self):
        return self.pm.open_ts_ms if self.pm else self.market.open_ts_ms

    @property
    def close_ms(self):
        cs = [c for c in (self.market.close_ts_ms, self.pm.close_ts_ms if self.pm else None) if c]
        return max(cs) if cs else None


def pair_group(va, vb):
    return GROUP_RISKY if "predictfun" in (va, vb) else GROUP_A


def member_row(m, seen_ms):
    pm = m.pm
    tok = (pm.token_ids + [None, None]) if pm else [None, None]
    return {"member_id": m.member_id, "group_key": m.group_key,
            "group": GROUP_RISKY if m.venue == "predictfun" else GROUP_A, "first_seen_ms": seen_ms,
            "venue": m.venue, "market": m.market.market_id, "slug": m.market.slug, "series": m.market.series,
            "flip": m.flip, "relation": m.relation, "pm_market": pm.market_id if pm else None,
            "pm_slug": pm.slug if pm else None, "pm_token_0": tok[0], "pm_token_1": tok[1],
            "open_ms": m.market.open_ts_ms, "close_ms": m.market.close_ts_ms,
            "created_ms": iso_to_ms((m.market.raw or {}).get("createdAt")) if m.market.raw else None,
            "fee": json.dumps(m.market.fee, default=str), "issues": "; ".join(m.issues)}


def members_from_pair(p, group):
    """Polymarket member + other-venue member for a match.Pair."""
    key = p.pm.market_id
    return [Member("polymarket", p.pm, key, False, p.relation, [], p.pm),
            Member(p.other.venue, p.other, key, p.flip, p.relation, list(p.issues), p.pm)]


# ---------- output ----------

class Sink:
    """Rows -> <root>/<UTC date>/<name>.csv.gz, appended as gzip members on flush()."""

    def __init__(self, root, name, cols):
        self.root, self.name, self.cols = Path(root), name, cols
        self.buf = []

    def add(self, row):
        self.buf.append(row)

    def take(self):
        rows, self.buf = self.buf, []
        return rows

    def flush(self):
        return self.write(self.take())

    def write(self, rows):
        by_date = {}
        for r in rows:
            by_date.setdefault(utc_date(r["recv_ms"]), []).append(r)
        for date, rs in by_date.items():
            path = self.root / date / f"{self.name}.csv.gz"
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists() or path.stat().st_size == 0
            with gzip.open(path, "at", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, self.cols, extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerows(rs)
        return len(rows)


class NullSink(Sink):
    """A sink that keeps nothing (a stream run without recording, e.g. inside the live bot)."""

    def add(self, row):
        pass


class PairsFile:
    def __init__(self, root):
        self.path = Path(root) / "pairs.csv"
        self.known = set()
        if self.path.exists():
            with open(self.path, newline="", encoding="utf-8") as f:
                self.known = {r["member_id"] + "|" + r["group_key"] for r in csv.DictReader(f)}

    def add(self, row):
        k = row["member_id"] + "|" + row["group_key"]
        if k in self.known:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists() or self.path.stat().st_size == 0
        with open(self.path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, PAIR_COLS)
            if new:
                w.writeheader()
            w.writerow(row)
        self.known.add(k)
        return True


# ---------- discovery (blocking REST, runs in a worker thread) ----------

def window_starts(now_s, length_s, ahead_s):
    """Starts of every `length_s` window that is open now or opens within ahead_s."""
    first = int(now_s) - int(now_s) % length_s
    return list(range(first, int(now_s + ahead_s) + 1, length_s))


class Discovery:
    def __init__(self, sc, predictfun_on, log):
        self.sc = sc
        self.predictfun_on = predictfun_on
        self.log = log
        self.resolver = match.Resolver()
        self.seen = set()               # market keys handled (accepted or rejected)
        self.missing = {}               # slug -> retry after (epoch s), for markets not listed yet
        self.last_relist = 0.0
        self.errors = Counter()

    def _try(self, key, fn):
        if self.missing.get(key, 0) > time.time():
            return None
        try:
            return fn()
        except Exception as e:
            self.missing[key] = time.time() + self.sc.retry_missing_s
            if "404" not in str(e) and "not_found" not in str(e).lower():
                self.errors[key.split(":")[0]] += 1
            return None

    def _limitless_member(self, m):
        k = ("limitless", m.market_id)
        if k in self.seen or (m.close_ts_ms and m.close_ts_ms < now_ms()):
            return []
        p = match.match_market(m, self.resolver)
        self.seen.add(k)
        if p is None or survey.tier(p) != "A":
            return []
        return members_from_pair(p, GROUP_A)

    def _predictfun_member(self, m):
        k = ("predictfun", m.market_id)
        if k in self.seen:
            return []
        p = match.match_market(m, self.resolver)
        self.seen.add(k)
        if p is None or p.relation == "mismatch" or p.checks.get("window") is False:
            return []
        return members_from_pair(p, GROUP_RISKY)

    def run_once(self):
        """New members to watch (each Limitless/Predict.fun member comes with its Polymarket member)."""
        out = []
        now = time.time()
        horizon = self.sc.pre_open_s
        if now - self.last_relist >= self.sc.relist_s:
            self.resolver = match.Resolver()
            self.last_relist = now
            try:
                for m in limitless.iter_markets(trade_type="clob"):
                    if m.series in self.sc.limitless_series:
                        out += self._limitless_member(m)
            except Exception as e:
                self.errors["limitless_list"] += 1
                self.log(f"[discovery] limitless listing failed: {e}")
        for series in self.sc.limitless_series:
            asset, length = series.split("-")[0], series.split("-")[1]
            if length in ("5min", "15min"):
                secs = 300 if length == "5min" else 900
                for s in window_starts(now, secs, horizon):
                    slug = f"{asset}-up-or-down-{5 if secs == 300 else 15}-min-{s}"
                    if ("limitless", slug) in self.seen:
                        continue
                    m = self._try(f"limitless:{slug}", lambda: limitless.get_market(slug))
                    if m:
                        out += self._limitless_member(m)
            else:
                m = self._try(f"limitless:{series}", lambda: limitless.get_market(series))
                if m:
                    out += self._limitless_member(m)
        if self.predictfun_on:
            for asset in self.sc.risky_assets:
                for s in window_starts(now, 300, horizon):
                    slug = f"{asset}-updown-5m-{s}"
                    cat = self._try(f"predictfun:{slug}", lambda: predictfun.get_category(slug))
                    for raw in (cat or {}).get("markets") or []:
                        m = predictfun.parse_market(raw, cat)
                        out += self._predictfun_member(m)
        for k in [k for k, t in self.missing.items() if t < now - 3600]:
            del self.missing[k]
        return out


# ---------- the recorder ----------

class Stream:
    def __init__(self, out_dir=None, sc=None, log=print, predictfun_on=False, record=True, on_opp=None):
        self.sc = sc or scfg()
        self.log = log or (lambda *_: None)
        root = Path(out_dir or cfg().paths.raw_dir.parent / "xvenue" / "stream")
        self.root = root
        lv = self.sc.levels
        Data = Sink if record else NullSink         # record=False keeps only events and pairs
        self.books_sink = Data(root, "books", book_cols(lv))
        self.trades_sink = Data(root, "trades", TRADE_COLS)
        self.opps_sink = Data(root, "opps", OPP_COLS)
        self.oracle_sink = Data(root, "oracle", ORACLE_COLS)
        # on_opp(key, yes_member, no_member, recv_ms, hit): called when an opportunity opens or changes
        # (hit as check_pair gives it) and once when it closes (hit None). key = (group key, yes venue, no venue)
        self.on_opp = on_opp
        self.events_sink = Sink(root, "events", EVENT_COLS)
        self.pairs = PairsFile(root)
        self.predictfun_on = predictfun.has_key() if predictfun_on is None else predictfun_on
        if self.predictfun_on:
            predictfun.set_network("mainnet")
        self.discovery = Discovery(self.sc, self.predictfun_on, self.log)
        self.members: Dict[Tuple[str, str], Member] = {}
        self.groups: Dict[str, Dict[str, Member]] = {}         # group key -> venue -> member
        self.books: Dict[Tuple[str, str], LocalBook] = {}
        self.pm_assets: Dict[str, Tuple[str, int]] = {}        # token id -> (market id, outcome)
        self.stats = Counter()
        self.open_opps: Dict[Tuple[str, str, str], tuple] = {}   # (group key, yes venue, no venue) -> last logged
        self.paper_series = set(getattr(self.sc, "paper_series", ()) or ())
        self.paper_delays = sorted(float(d) for d in (getattr(self.sc, "paper_delays_s", ()) or ()))
        self.paper_eps: Dict[Tuple[str, str, str], dict] = {}     # open paper episodes
        self.paper_total = Counter()                                   # since start, for the status line
        self.paper_sink = Data(root, "paper", paper_cols(self.paper_delays))
        self.changed = {v: asyncio.Event() for v in ("polymarket", "limitless", "predictfun")}
        self.stop = asyncio.Event()
        self.pool = ThreadPoolExecutor(max_workers=2)      # discovery (REST) and file writes

    # --- bookkeeping ---

    def event(self, venue, ev, detail=""):
        self.events_sink.add({"recv_ms": now_ms(), "venue": venue, "event": ev, "detail": detail})

    def add_members(self, members):
        added = []
        for m in members:
            if m.key in self.members:          # e.g. a Polymarket market already brought in by another venue
                continue
            self.members[m.key] = m
            self.groups.setdefault(m.group_key, {})[m.venue] = m
            self.books[m.key] = LocalBook(m.venue, m.market.market_id)
            if m.venue == "polymarket":
                for i, tok in enumerate(m.market.token_ids[:2]):
                    self.pm_assets[tok] = (m.market.market_id, i)
            self.pairs.add(member_row(m, now_ms()))
            self.event(m.venue, "add", m.member_id)
            self.changed[m.venue].set()
            added.append(m)
        return added

    def drop_finished(self, now):
        gone = [k for k, m in self.members.items()
                if m.close_ms and now >= m.close_ms + self.sc.post_close_s * 1000]
        for k in gone:
            m = self.members.pop(k)
            self.books.pop(k, None)
            g = self.groups.get(m.group_key, {})
            g.pop(m.venue, None)
            if not g:
                self.groups.pop(m.group_key, None)
            if m.venue == "polymarket":
                for tok in m.market.token_ids[:2]:
                    self.pm_assets.pop(tok, None)
            self.event(m.venue, "drop", m.member_id)
            self.changed[m.venue].set()
            if not g:
                self.paper_close_all(now, {m.group_key})
        return gone

    def watching(self, venue, now=None):
        """Members of `venue` inside their watch window."""
        now = now or now_ms()
        pre = self.sc.pre_open_s * 1000
        return [m for m in self.members.values() if m.venue == venue and (not m.open_ms or now >= m.open_ms - pre)]

    # --- book updates ---

    def on_book(self, key):
        """A book changed: store it if its top levels changed, then check its group's pairs."""
        b = self.books.get(key)
        if b is None:
            return
        self.stats[f"{key[0]}_msgs"] += 1
        if not b.changed(self.sc.levels):
            return
        self.books_sink.add(b.row(self.sc.levels))
        self.stats["book_rows"] += 1
        m = self.members.get(key)
        if m is not None:
            self.check_group(m.group_key, key[0], b.recv_ms)

    def common_top(self, m):
        """This member's top levels in the group's YES terms (Polymarket outcome 0)."""
        b = self.books.get(m.key)
        if b is None or b.recv_ms is None:
            return None
        bids, asks = b.top(self.sc.levels)
        return flip_top(bids, asks) if m.flip else (bids, asks)

    def check_group(self, gk, venue, recv_ms):
        """Re-check every pair of the group that includes `venue`. An opportunity is logged when it opens,
        whenever its prices or size change, and once more (shares 0) when it closes."""
        g = self.groups.get(gk) or {}
        if venue not in g:
            return
        for va, vb in itertools.combinations(sorted(g), 2):
            if venue not in (va, vb):
                continue
            ma, mb = g[va], g[vb]
            group = pair_group(va, vb)
            # once either market has closed its books are resolution leftovers, not tradable prices
            trading = all(not m.market.close_ts_ms or recv_ms < m.market.close_ts_ms for m in (ma, mb))
            ta, tb = self.common_top(ma), self.common_top(mb)
            if trading and (ta is None or tb is None):
                continue
            found = {} if not trading else {
                (yes_v, no_v): rest for yes_v, no_v, *rest in check_pair((va, ta, ma.market.fee),
                                                                         (vb, tb, mb.market.fee))}
            for yes_v, no_v in ((va, vb), (vb, va)):
                k = (gk, yes_v, no_v)
                hit = found.get((yes_v, no_v))
                if hit is None:
                    if k in self.open_opps:
                        del self.open_opps[k]
                        self._log_opp(gk, va, vb, group, g[yes_v], g[no_v], recv_ms, None)
                        self._paper_close(k, recv_ms)
                        self._notify(k, g[yes_v], g[no_v], recv_ms, None)
                    continue
                edge, shares, profit, cost, ypx, npx = hit
                sig = (round(edge, 6), round(shares, 4), ypx, npx)
                if self.open_opps.get(k) == sig:
                    continue
                if k not in self.open_opps:
                    self.stats[f"opps_{group}"] += 1
                    self._paper_open(k, g, recv_ms, hit)
                else:
                    self._paper_update(k, recv_ms, hit)
                self.open_opps[k] = sig
                self._log_opp(gk, va, vb, group, g[yes_v], g[no_v], recv_ms, hit)
                self._notify(k, g[yes_v], g[no_v], recv_ms, hit)

    def _notify(self, k, my, mn, recv_ms, hit):
        if self.on_opp is None:
            return
        try:
            self.on_opp(k, my, mn, recv_ms, hit)
        except Exception as e:             # a bug in the callback must not stop the feeds
            self.stats["on_opp_errors"] += 1
            self.event("system", "on_opp_error", f"{type(e).__name__}: {e}"[:300])

    # --- paper trading ---
    # One row per opportunity episode of a paper-traded series: the gap as it opened, how long it lasted, and
    # for each simulated reaction delay d whether it was still open d seconds later and what it offered then
    # (the state in force at open + d; a trade takes it once, then the episode is done for that bot).

    def _paper_open(self, k, g, recv_ms, hit):
        lim = g.get("limitless")
        series = lim.market.series if lim else None
        if series not in self.paper_series:
            return
        gk, yes_v, no_v = k
        self.paper_eps[k] = {"open_ms": recv_ms, "series": series, "group_key": gk,
                             "market_close_ms": min(m.market.close_ts_ms or 0 for m in g.values()) or None,
                             "buy_yes_on": g[yes_v].member_id, "buy_no_on": g[no_v].member_id,
                             "open": hit, "hit": hit, "hit_ms": recv_ms, "max_profit": hit[2], "updates": 0,
                             "fills": {}}
        self._paper_fill(self.paper_eps[k], recv_ms)

    def _paper_fill(self, ep, now_ms_):
        """Fill every bot whose order would have arrived by now with the state in force at that moment."""
        for d in self.paper_delays:
            if d not in ep["fills"] and ep["open_ms"] + d * 1000 <= now_ms_:
                ep["fills"][d] = ep["hit"]

    def _paper_update(self, k, recv_ms, hit):
        ep = self.paper_eps.get(k)
        if ep is None:
            return
        self._paper_fill(ep, recv_ms - 1)          # bots arriving before this change saw the previous state
        ep["hit"], ep["hit_ms"] = hit, recv_ms
        ep["max_profit"] = max(ep["max_profit"], hit[2])
        ep["updates"] += 1
        self._paper_fill(ep, recv_ms)

    def _paper_close(self, k, recv_ms, forced=False):
        ep = self.paper_eps.pop(k, None)
        if ep is None:
            return
        self._paper_fill(ep, recv_ms - 1)
        e, sh, pr, co, ypx, npx = ep["open"]
        row = {"recv_ms": recv_ms, "open_ms": ep["open_ms"], "close_ms": None if forced else recv_ms,
               "duration_s": round((recv_ms - ep["open_ms"]) / 1000, 3), "series": ep["series"],
               "group_key": ep["group_key"], "market_close_ms": ep["market_close_ms"],
               "buy_yes_on": ep["buy_yes_on"], "buy_no_on": ep["buy_no_on"], "open_edge": round(e, 6),
               "open_shares": round(sh, 4), "open_cost": round(co, 6), "open_profit": round(pr, 6),
               "open_yes_px": ypx, "open_no_px": npx, "max_profit": round(ep["max_profit"], 6),
               "updates": ep["updates"]}
        for d in self.paper_delays:
            f = ep["fills"].get(d)
            row[f"d{d:g}_filled"] = f is not None
            if f is not None:
                row.update({f"d{d:g}_shares": round(f[1], 4), f"d{d:g}_cost": round(f[3], 6),
                            f"d{d:g}_profit": round(f[2], 6), f"d{d:g}_edge": round(f[0], 6)})
        self.paper_sink.add(row)
        if not forced:
            dur = row["duration_s"]
            for name, ok in (("<0.5s", dur < 0.5), (">=0.5s", dur >= 0.5), (">=1s", dur >= 1), (">=2s", dur >= 2)):
                if ok:
                    self.paper_total[name] += pr
                    self.paper_total[name + " n"] += 1

    def paper_close_all(self, recv_ms, group_keys=None):
        for k in [k for k in self.paper_eps if group_keys is None or k[0] in group_keys]:
            self.open_opps.pop(k, None)
            self._paper_close(k, recv_ms, forced=True)

    def _log_opp(self, gk, va, vb, group, by, bn, recv_ms, hit):
        edge, shares, profit, cost, ypx, npx = hit if hit else (None, 0.0, 0.0, 0.0, None, None)
        self.opps_sink.add({
            "recv_ms": recv_ms, "group_key": gk, "pair": f"{va}-{vb}", "group": group,
            "buy_yes_on": by.member_id, "buy_no_on": bn.member_id,
            "unit_edge": None if edge is None else round(edge, 6), "shares": round(shares, 4),
            "profit": round(profit, 6), "cost": round(cost, 6), "yes_px": ypx, "no_px": npx,
            "age_yes_ms": recv_ms - self.books[by.key].recv_ms if by.key in self.books else None,
            "age_no_ms": recv_ms - self.books[bn.key].recv_ms if bn.key in self.books else None})

    # --- Polymarket ---

    def handle_polymarket(self, raw, recv):
        if raw in ("PONG", "PING"):
            return
        msgs = json.loads(raw)
        for x in msgs if isinstance(msgs, list) else [msgs]:
            et = x.get("event_type")
            ts = int(x["timestamp"]) if x.get("timestamp") else None
            if et == "book":
                mid, out = self.pm_assets.get(x.get("asset_id"), (None, None))
                if out == 0:
                    b = self.books.get(("polymarket", mid))
                    if b is not None:
                        b.replace(((l["price"], l["size"]) for l in x.get("bids") or []),
                                  ((l["price"], l["size"]) for l in x.get("asks") or []), recv, ts, x.get("hash"))
                        self.on_book(("polymarket", mid))
            elif et == "price_change":
                touched = set()
                for c in x.get("price_changes") or []:
                    mid, out = self.pm_assets.get(c.get("asset_id"), (None, None))
                    b = self.books.get(("polymarket", mid)) if out == 0 else None
                    if b is None:
                        continue
                    b.set_level("bid" if c.get("side") == "BUY" else "ask", c["price"], c["size"], recv, ts,
                                c.get("hash"))
                    touched.add(("polymarket", mid))
                for k in touched:
                    self.on_book(k)
            elif et == "last_trade_price":
                mid, out = self.pm_assets.get(x.get("asset_id"), (None, None))
                if mid is not None:
                    self.trades_sink.add({"recv_ms": recv, "venue_ts_ms": ts, "venue": "polymarket",
                                          "market_id": mid, "outcome": out, "side": x.get("side"),
                                          "price": x.get("price"), "size": x.get("size"),
                                          "fee_rate_bps": x.get("fee_rate_bps"),
                                          "tx_hash": x.get("transaction_hash")})
                    self.stats["trades"] += 1

    async def run_polymarket(self):
        """One connection per market: Polymarket drops a connection whose send buffer fills (1013 "slow
        consumer"), which happens on a single shared connection when the busiest markets burst."""
        conns: Dict[str, asyncio.Task] = {}
        try:
            while not self.stop.is_set():
                want = {m.market.market_id: tuple(m.market.token_ids[:2]) for m in self.watching("polymarket")}
                for mid in [k for k in conns if k not in want or conns[k].done()]:
                    conns.pop(mid).cancel()
                for mid, toks in want.items():
                    if mid not in conns and len(toks) == 2:
                        conns[mid] = asyncio.create_task(self._polymarket_conn(mid, list(toks)))
                await self._wait_change("polymarket", 5)
        finally:
            for t in conns.values():
                t.cancel()

    async def _polymarket_conn(self, mid, tokens):
        import websockets

        backoff = 1
        while not self.stop.is_set():
            try:
                async with websockets.connect(PM_WS, ping_interval=None, max_size=None, max_queue=None) as ws:
                    await ws.send(json.dumps({"type": "market", "assets_ids": tokens, "custom_feature_enabled": True}))
                    self.event("polymarket", "connect", mid)
                    backoff = 1
                    pinger = asyncio.create_task(self._pinger(ws))
                    try:
                        async for raw in ws:
                            self.handle_polymarket(raw, now_ms())
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.stats["polymarket_reconnects"] += 1
                self.event("polymarket", "disconnect", f"{mid} {str(e)[:180]}")
            await asyncio.sleep(min(backoff, 10))
            backoff *= 2

    @staticmethod
    async def _pinger(ws, every_s=10):
        try:
            while True:
                await asyncio.sleep(every_s)
                await ws.send("PING")
        except asyncio.CancelledError:
            raise
        except Exception:
            return          # socket closed: the reader sees it and reconnects

    # --- Limitless ---

    def handle_limitless_book(self, data, recv):
        slug = data.get("marketSlug")
        b = self.books.get(("limitless", slug))
        if b is None:
            return
        ob = data.get("orderbook") or {}
        b.replace(((l["price"], l["size"] / limitless.SCALE) for l in ob.get("bids") or []),
                  ((l["price"], l["size"] / limitless.SCALE) for l in ob.get("asks") or []),
                  recv, iso_to_ms(data.get("timestamp")), data.get("version"))
        self.on_book(("limitless", slug))

    async def run_limitless(self):
        import socketio

        sio = socketio.AsyncClient(reconnection=True, reconnection_delay=1, reconnection_delay_max=10)
        current = {"slugs": []}

        async def subscribe():
            slugs = sorted(m.market.market_id for m in self.watching("limitless"))
            current["slugs"] = slugs
            await sio.emit("subscribe_market_prices", {"marketSlugs": slugs}, namespace="/markets")
            self.event("limitless", "subscribe", f"{len(slugs)} markets")

        @sio.on("connect", namespace="/markets")
        async def on_connect():
            self.event("limitless", "connect")
            await subscribe()

        @sio.on("disconnect", namespace="/markets")
        async def on_disconnect(*_):
            self.stats["limitless_reconnects"] += 1
            self.event("limitless", "disconnect")

        @sio.on("orderbookUpdate", namespace="/markets")
        async def on_book(data):
            self.handle_limitless_book(data, now_ms())

        @sio.on("oraclePriceData", namespace="/markets")
        async def on_oracle(data):
            self.oracle_sink.add({"recv_ms": now_ms(), "venue_ts_ms": data.get("timestamp"), "venue": "limitless",
                                  "market_id": data.get("marketSlug"), "source": data.get("source"),
                                  "value": data.get("value")})

        while not self.stop.is_set():
            if not self.watching("limitless"):
                await self._wait_change("limitless", 5)
                continue
            try:
                if not sio.connected:
                    await sio.connect(LIM_WS, namespaces=["/markets"], transports=["websocket"])
                await self._wait_change("limitless", 5)
                if sio.connected:
                    slugs = sorted(m.market.market_id for m in self.watching("limitless"))
                    if slugs != current["slugs"]:
                        await subscribe()
            except Exception as e:
                self.stats["limitless_reconnects"] += 1
                self.event("limitless", "error", str(e)[:200])
                await asyncio.sleep(5)
        if sio.connected:
            await sio.disconnect()

    # --- Predict.fun ---

    def handle_predictfun(self, x, recv):
        topic = x.get("topic") or ""
        if not topic.startswith("predictOrderbook/"):
            return
        d = x.get("data") or {}
        mid = str(d.get("marketId") or topic.split("/", 1)[1])
        b = self.books.get(("predictfun", mid))
        if b is None:
            return
        b.replace(d.get("bids") or [], d.get("asks") or [], recv, d.get("updateTimestampMs"), d.get("version"))
        self.on_book(("predictfun", mid))

    async def run_predictfun(self):
        import websockets

        if not self.predictfun_on:
            return
        backoff = 1
        rid = itertools.count(1)
        while not self.stop.is_set():
            if not self.watching("predictfun"):
                await self._wait_change("predictfun", 5)
                continue
            try:
                async with websockets.connect(PF_WS, additional_headers={"x-api-key": predictfun.api_key()},
                                              ping_interval=None, max_size=None) as ws:
                    subscribed = set()
                    self.event("predictfun", "connect")
                    backoff = 1
                    self.changed["predictfun"].set()
                    while not self.stop.is_set():
                        if self.changed["predictfun"].is_set():
                            self.changed["predictfun"].clear()
                            want = {f"predictOrderbook/{m.market.market_id}" for m in self.watching("predictfun")}
                            for t in sorted(want - subscribed):
                                await ws.send(json.dumps({"method": "subscribe", "requestId": next(rid), "params": [t]}))
                            for t in sorted(subscribed - want):
                                await ws.send(json.dumps({"method": "unsubscribe", "requestId": next(rid),
                                                          "params": [t]}))
                            subscribed = want
                        try:
                            raw = await asyncio.wait_for(ws.recv(), 1.0)
                        except asyncio.TimeoutError:
                            continue
                        x = json.loads(raw)
                        if x.get("topic") == "heartbeat":
                            await ws.send(json.dumps({"method": "heartbeat", "data": x.get("data")}))
                        elif x.get("type") == "R" and not x.get("success"):
                            self.event("predictfun", "subscribe_error", json.dumps(x.get("error"))[:200])
                        elif x.get("type") == "M":
                            self.handle_predictfun(x, now_ms())
            except Exception as e:
                self.stats["predictfun_reconnects"] += 1
                self.event("predictfun", "disconnect", str(e)[:200])
                await asyncio.sleep(min(backoff, 10))
                backoff *= 2

    # --- loops ---

    async def _wait_change(self, venue, timeout):
        """Wait up to `timeout` for the venue's watch list to change; True (and the flag cleared) if it did."""
        try:
            await asyncio.wait_for(self.changed[venue].wait(), timeout)
        except asyncio.TimeoutError:
            return False
        self.changed[venue].clear()
        return True

    async def run_discovery(self):
        loop = asyncio.get_running_loop()
        while not self.stop.is_set():
            t0 = time.time()
            try:
                new = await loop.run_in_executor(self.pool, self.discovery.run_once)
                added = self.add_members(new)
                if added:
                    shown = ", ".join(m.member_id for m in added if m.venue != "polymarket")
                    self.log(f"+{len(added)} markets: {shown[:200]}")
            except Exception as e:
                self.log(f"[discovery] error: {e}")
            now = now_ms()
            self.drop_finished(now)
            for v in self.changed:          # watch windows open as time passes
                if any(m.open_ms and 0 <= now - (m.open_ms - self.sc.pre_open_s * 1000) < self.sc.discovery_s * 1000
                       for m in self.members.values() if m.venue == v):
                    self.changed[v].set()
            await self._sleep(max(0.0, self.sc.discovery_s - (time.time() - t0)))

    async def _sleep(self, s):
        try:
            await asyncio.wait_for(self.stop.wait(), s)
        except asyncio.TimeoutError:
            pass

    async def run_writer(self, status_every_s=60):
        loop = asyncio.get_running_loop()
        last_status = last_beat = time.time()
        while not self.stop.is_set():
            await self._sleep(self.sc.flush_s)
            now = time.time()
            if now - last_beat > self.sc.flush_s + 30:
                # the machine slept (or the loop froze): books are stale until the feeds reconnect, so
                # open paper episodes are cut and not counted
                self.event("system", "gap", f"{now - last_beat:.0f}s")
                self.paper_close_all(now_ms())
            last_beat = now
            batches = [(sink, sink.take()) for sink in self.sinks()]     # swap buffers in the loop thread
            await loop.run_in_executor(self.pool, lambda: [sink.write(rows) for sink, rows in batches])
            if time.time() - last_status >= status_every_s:
                self.log(self.status(time.time() - last_status))
                self.event("system", "heartbeat")
                last_status = time.time()

    def sinks(self):
        return (self.books_sink, self.trades_sink, self.opps_sink, self.oracle_sink, self.events_sink,
                self.paper_sink)

    def flush(self):
        for s in self.sinks():
            s.flush()

    def status(self, window_s):
        by_venue = Counter(m.venue for m in self.members.values())
        live = {v: len(self.watching(v)) for v in ("polymarket", "limitless", "predictfun")}
        st = self.stats
        msg = (f"[{datetime.now(timezone.utc):%H:%M:%S}] markets {dict(by_venue)} (live {live}); last {window_s:.0f}s: "
               f"msgs pm {st['polymarket_msgs']} lim {st['limitless_msgs']} pf {st['predictfun_msgs']}, "
               f"book rows {st['book_rows']}, trades {st['trades']}, "
               f"opps A {st['opps_' + GROUP_A]} risky {st['opps_' + GROUP_RISKY]}")
        rec = {k: v for k, v in st.items() if k.endswith("reconnects")}
        if rec:
            msg += f", reconnects {rec}"
        if self.discovery.errors:
            msg += f", discovery errors {dict(self.discovery.errors)}"
            self.discovery.errors.clear()
        if self.paper_series:
            t = self.paper_total
            msg += ("\n           paper BTC (profit at open, by how long the gap lasted): "
                    + ", ".join(f"{b} {t[b + ' n']} ${t[b]:.2f}" for b in ("<0.5s", ">=0.5s", ">=1s", ">=2s")))
        self.stats.clear()
        return msg

    async def run(self, duration_s=None):
        if not self.predictfun_on:
            self.log("predict.fun off (default; --predictfun to add it): recording tier A only")
        self.log(f"recording to {self.root} (Ctrl+C to stop)")
        tasks = [asyncio.create_task(c) for c in (self.run_discovery(), self.run_polymarket(), self.run_limitless(),
                                                   self.run_predictfun(), self.run_writer())]
        try:
            if duration_s:
                await self._sleep(duration_s)
            else:
                await self.stop.wait()
        finally:
            self.stop.set()
            for v in self.changed.values():
                v.set()
            await asyncio.wait(tasks, timeout=15)
            for t in tasks:
                t.cancel()
            self.paper_close_all(now_ms())
            self.flush()
            self.pool.shutdown(wait=False)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--duration", type=float, help="seconds to run (default: until Ctrl+C)")
    ap.add_argument("--out", type=Path, help="output folder (default data/xvenue/stream)")
    ap.add_argument("--predictfun", action="store_true",
                    help="also record the risky Predict.fun group (needs PREDICT_FUN_API_KEY)")
    a = ap.parse_args(argv)
    s = Stream(a.out, predictfun_on=a.predictfun and predictfun.has_key())
    try:
        asyncio.run(s.run(a.duration))
    except KeyboardInterrupt:
        s.flush()
        print("stopped")


if __name__ == "__main__":
    main()
