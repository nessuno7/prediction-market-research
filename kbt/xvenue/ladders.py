"""Read-only scanner for mispriced Polymarket BTC strike ladders. Places nothing.

    python -m kbt.xvenue.ladders                  # scan every 5 s until Ctrl+C
    python -m kbt.xvenue.ladders --report         # summarize what was logged

"Bitcoin above ___ on <date>?" (one yes/no market per strike) and "Bitcoin price on <date>?" (one market per
price range) settle on the same number: the Binance BTC/USDT 1-minute candle closing at noon ET. So their
prices must fit together. A set of buys that pays at least $M whatever BTC does, for less than $M after fees,
is free money. Checked families, per date:
  - ladder order:   Yes "above K1" + No "above K2" (K1 < K2) pays at least $1
  - ranges:         Yes on every range pays $1; No on every range pays $(n - 1)
  - ladder + range: No "above a" + Yes "a-b" + Yes "above b" pays $1 (except exactly at b), and
                    Yes "above a" + No "a-b" + No "above b" pays $2
Each combination's guaranteed payout is computed over every BTC price region, including prices exactly on a
strike; a combination that only fails exactly on a strike is logged with exact_risk = 1.

Every 5 s it fetches all the ladders' books in one request, walks the books to find how many sets can be
bought while each costs less than its payout after the taker fee, and logs those to
data/xvenue/ladders/<UTC date>/hits.csv.gz. Market list refreshed every 10 minutes.
"""
import argparse
import itertools
import json
import math
import re
import time
from pathlib import Path

import requests

from kbt.xvenue.stream import Sink, unit_fee

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
ROOT = Path(__file__).resolve().parents[2] / "data" / "xvenue" / "ladders"
HIT_COLS = ["recv_ms", "date_key", "family", "legs", "payout", "edge", "shares", "cost", "profit", "exact_risk",
            "book_age_ms"]
INF = math.inf


# ---------- markets ----------

def _num(s):
    return float(s.replace(",", "").replace("$", "").strip())


def parse_range(title):
    """'38,000-40,000' -> (38000, 40000); '<38,000' -> (-inf, 38000); '>56,000' -> (56000, inf)."""
    t = title.replace("\u2013", "-").strip()
    if t.startswith("<"):
        return (-INF, _num(t[1:]))
    if t.startswith(">"):
        return (_num(t[1:]), INF)
    a, b = re.split(r"\s*-\s*", t, maxsplit=1)
    return (_num(a), _num(b))


def _fee(m):
    fs = m.get("feeSchedule") or {}
    if not m.get("feesEnabled") or not fs:
        return {"enabled": False}
    return {"enabled": True, "rate": fs.get("rate", 0), "exponent": fs.get("exponent", 1),
            "taker_only": fs.get("takerOnly", True)}


def discover():
    """{date_key: {"above": [market], "range": [market], "end": iso}} for open BTC ladders. A market:
    {"kind", "lo", "hi", "yes", "label", "fee"}; "above K" is lo = K (pays if price > K), a range is lo <= price < hi."""
    out = {}
    offset = 0
    while True:
        evs = requests.get(f"{GAMMA}/events", params={"closed": "false", "tag_slug": "bitcoin", "limit": 100,
                                                       "offset": offset}, timeout=20).json()
        for e in evs:
            slug = e.get("slug", "")
            m = re.match(r"bitcoin-(above|price)-on-(.+)$", slug)
            if not m:
                continue
            kind, key = m.groups()
            d = out.setdefault(key, {"above": [], "range": [], "end": e.get("endDate")})
            if d["end"] != e.get("endDate"):           # different settlement time: never mix
                continue
            for mk in e.get("markets") or []:
                if mk.get("closed") or not mk.get("clobTokenIds"):
                    continue
                try:
                    toks = json.loads(mk["clobTokenIds"])
                    title = mk.get("groupItemTitle") or ""
                    lo, hi = (_num(title), INF) if kind == "above" else parse_range(title)
                except (ValueError, TypeError):
                    continue
                d["above" if kind == "above" else "range"].append(
                    {"kind": kind, "lo": lo, "hi": hi, "yes": toks[0], "label": title, "fee": _fee(mk)})
        if len(evs) < 100:
            break
        offset += 100
    for d in out.values():
        d["above"].sort(key=lambda x: x["lo"])
        d["range"].sort(key=lambda x: x["lo"])
    return {k: d for k, d in out.items() if d["above"] or d["range"]}


# ---------- payouts ----------

def pays(mk, yes, x):
    """$1 if the leg (market mk, Yes if yes else No) pays at settlement price x."""
    if mk["kind"] == "above":
        hit = x > mk["lo"]
    else:
        hit = mk["lo"] <= x < mk["hi"]
    return 1.0 if hit == yes else 0.0


def min_payout(legs):
    """(guaranteed payout over open price regions, guaranteed payout including prices exactly on a strike)."""
    ks = sorted({v for mk, _ in legs for v in (mk["lo"], mk["hi"]) if math.isfinite(v)})
    if not ks:
        ks = [0.0]
    inner = [ks[0] - 1] + [(a + b) / 2 for a, b in zip(ks, ks[1:])] + [ks[-1] + 1]
    f = lambda x: sum(pays(mk, y, x) for mk, y in legs)
    open_min = min(f(x) for x in inner)
    return open_min, min(open_min, min(f(k) for k in ks))


def families(d):
    """Candidate leg sets [(market, yes?)] for one date."""
    A, R = d["above"], d["range"]
    for a, b in itertools.combinations(A, 2):
        yield "ladder_order", [(a, True), (b, False)]
    if len(R) >= 2:
        yield "ranges_yes", [(r, True) for r in R]
        yield "ranges_no", [(r, False) for r in R]
    by_k = {mk["lo"]: mk for mk in A}
    for r in R:
        lo, hi = by_k.get(r["lo"]), by_k.get(r["hi"])
        if (math.isfinite(r["lo"]) and lo is None) or (math.isfinite(r["hi"]) and hi is None):
            continue
        legs1 = ([(lo, False)] if lo else []) + [(r, True)] + ([(hi, True)] if hi else [])
        legs2 = ([(lo, True)] if lo else []) + [(r, False)] + ([(hi, False)] if hi else [])
        yield "ladder_range_yes", legs1
        yield "ladder_range_no", legs2


# ---------- books ----------

def fetch_books(tokens):
    """{yes token: (bids desc [(px, sz)], asks asc [(px, sz)], server ms)} in chunks of 100."""
    out = {}
    toks = list(tokens)
    for i in range(0, len(toks), 100):
        r = requests.post(f"{CLOB}/books", json=[{"token_id": t} for t in toks[i:i + 100]], timeout=15)
        r.raise_for_status()
        for b in r.json():
            bids = sorted(((float(x["price"]), float(x["size"])) for x in b.get("bids") or []), reverse=True)
            asks = sorted((float(x["price"]), float(x["size"])) for x in b.get("asks") or [])
            out[b["asset_id"]] = (bids, asks, int(b.get("timestamp") or 0))
    return out


def leg_asks(books, mk, yes):
    """Asks for buying the leg: Yes from the Yes book, No as 1 - Yes bids."""
    b = books.get(mk["yes"])
    if b is None:
        return None
    bids, asks, _ = b
    return list(asks) if yes else [(round(1 - p, 10), q) for p, q in bids]


def walk(leg_books, fees, payout):
    """Buy one of every leg per set while a set costs < payout after fees. -> (first-set edge, sets, cost)."""
    books = [[list(x) for x in lb] for lb in leg_books]
    first, sets, cost = None, 0.0, 0.0
    while all(books):
        unit = sum(b[0][0] + (unit_fee("polymarket", b[0][0], f) or 0.0) for b, f in zip(books, fees))
        if first is None:
            first = payout - unit
        if unit >= payout - 1e-9:
            break
        q = min(b[0][1] for b in books)
        sets, cost = sets + q, cost + q * unit
        for b in books:
            b[0][1] -= q
            if b[0][1] <= 1e-9:
                b.pop(0)
    return first, sets, cost


def scan(markets, books, now_ms):
    hits = []
    for key, d in markets.items():
        for fam, legs in families(d):
            open_min, exact_min = min_payout(legs)
            if open_min < 1:
                continue
            lbs = [leg_asks(books, mk, y) for mk, y in legs]
            if any(not lb for lb in lbs):
                continue
            first, sets, cost = walk(lbs, [mk["fee"] for mk, _ in legs], open_min)
            if first is None or first <= 0 or sets <= 0:
                continue
            age = max(now_ms - books[mk["yes"]][2] for mk, _ in legs)
            hits.append({"recv_ms": now_ms, "date_key": key, "family": fam,
                         "legs": " + ".join(f"{'Yes' if y else 'No'} {mk['kind']} {mk['label']}" for mk, y in legs),
                         "payout": open_min, "edge": round(first, 5), "shares": round(sets, 2),
                         "cost": round(cost, 4), "profit": round(sets * open_min - cost, 4),
                         "exact_risk": int(exact_min < open_min), "book_age_ms": age})
    return hits


# ---------- loop / report ----------

def run(every_s=5.0, rediscover_s=600.0, out=print):
    sink = Sink(ROOT, "hits", HIT_COLS)
    markets, last_disc, polls, n_hits, best = {}, 0.0, 0, 0, None
    last_summary = time.time()
    out(f"scanning BTC ladders every {every_s:g} s; logging to {ROOT} (Ctrl+C to stop)")
    while True:
        t0 = time.time()
        try:
            if t0 - last_disc > rediscover_s:
                markets, last_disc = discover(), t0
                out(f"{len(markets)} dates: " + ", ".join(f"{k} ({len(d['above'])} strikes, {len(d['range'])} ranges)"
                                                           for k, d in sorted(markets.items())))
            toks = {mk["yes"] for d in markets.values() for mk in d["above"] + d["range"]}
            books = fetch_books(toks)
            hits = scan(markets, books, int(time.time() * 1000))
            for h in hits:
                sink.add(h)
                if best is None or h["profit"] > best["profit"]:
                    best = h
            n_hits += len(hits)
            polls += 1
            if hits:
                sink.flush()
        except Exception as e:
            out(f"poll failed: {type(e).__name__}: {str(e)[:150]}")
        if time.time() - last_summary >= 60:
            out(time.strftime("[%H:%M:%S] ") + f"{polls} polls, {n_hits} hits"
                + (f"; best ${best['profit']:.2f} ({best['family']} {best['date_key']}, {best['shares']:g} sets)"
                   if best else ""))
            polls, n_hits, best, last_summary = 0, 0, None, time.time()
        time.sleep(max(0.0, every_s - (time.time() - t0)))


def report():
    import pandas as pd
    fs = sorted(ROOT.glob("*/hits.csv.gz"))
    if not fs:
        print("nothing logged yet")
        return
    h = pd.concat(pd.read_csv(f) for f in fs).sort_values("recv_ms")
    # an episode: the same leg set hit in consecutive polls (gap < 15 s)
    h["new"] = h.groupby("legs").recv_ms.diff().fillna(1e9) > 15_000
    h["ep"] = h.groupby("legs").new.cumsum()
    ep = h.groupby(["legs", "ep"]).agg(family=("family", "first"), date=("date_key", "first"),
                                        start=("recv_ms", "min"), end=("recv_ms", "max"), polls=("recv_ms", "size"),
                                        best_profit=("profit", "max"), first_profit=("profit", "first"),
                                        shares=("shares", "first"), edge=("edge", "first"),
                                        exact_risk=("exact_risk", "max")).reset_index()
    ep["lasted_s"] = (ep.end - ep.start) / 1000
    hours = (h.recv_ms.max() - h.recv_ms.min()) / 3.6e6
    print(f"{len(h)} hit rows, {len(ep)} episodes over {hours:.1f} h")
    print(ep.groupby("family").agg(episodes=("polls", "size"), first_profit=("first_profit", "sum"),
                                   median_lasted_s=("lasted_s", "median"), exact_risk=("exact_risk", "sum"))
          .round(2).to_string())
    print("\nlargest episodes:")
    cols = ["family", "date", "legs", "edge", "shares", "first_profit", "lasted_s", "exact_risk"]
    print(ep.sort_values("first_profit", ascending=False)[cols].head(15).to_string(index=False))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--report", action="store_true", help="summarize the log instead of scanning")
    ap.add_argument("--every", type=float, default=5.0, help="seconds between scans")
    a = ap.parse_args(argv)
    if a.report:
        report()
        return
    try:
        run(a.every)
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
