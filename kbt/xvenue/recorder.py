"""Order-book recorder for same-source pairs: Polymarket against Limitless, Predict.fun and Myriad.

    python -m kbt.xvenue.recorder                    # run until Ctrl+C
    python -m kbt.xvenue.recorder --duration 600     # ten minutes
    python -m kbt.xvenue.recorder --once             # one pass over every live pair, then exit

What it records: every pair whose tier is in config.yaml `xvenue.recorder.tiers`. Pairs come from
kbt.xvenue.match (venue-published links) and tiers from kbt.xvenue.survey.tier, plus one recorder tier:
    myriad-sports   every Myriad sports market (topic "Sports"/"Esports") paired with Polymarket, whatever its
                    survey tier except C (outright mismatch). Myriad's team resolves these by hand, so the
                    two venues could settle differently; unlinked ones are matched by title search.
Predict.fun needs PREDICT_FUN_API_KEY (mainnet); without it, it is skipped.

    discovery thread   every refresh_s: list Limitless clob/group markets, Predict.fun (mainnet only) and
                       Myriad order-book sports markets, match new ones, keep the target tiers
                       every fast_refresh_s: ask each short Limitless series (5m/15m/hourly) for its current
                       market, so a new market is picked up within seconds of opening
    main loop          polls due pairs, up to `batch` per other venue at a time (fast pairs first): one batched
                       POST /books for the Polymarket side and one GET per market on the other venues, all in
                       parallel, so both books are fetched within about a second of each other. When there
                       are more slow pairs than a venue's rate allows, their interval stretches.
                       short markets (<= fast_max_duration_s) every fast_interval_s, from pre_open_s before
                       they open until they close; everything else every slow_interval_s until close

Output (git-ignored, under data/xvenue/books/):
    pairs.csv                   one row per pair, written when first seen: ids, tokens, flip, tier, times, fees
    <UTC date>/books.csv.gz     one row per book: recv_ms, req_ms, venue_ts_ms, pair_id, venue, market_id,
                                outcome, n_bids, n_asks, bid_px_1, bid_sz_1, ..., ask_px_1, ask_sz_1, ...
                                Polymarket and Myriad rows come in pairs (outcome 0 and 1, separate books).
                                Limitless and Predict.fun publish one book (outcome 0); outcome 1 is its mirror
                                (models.flip_levels). `flip` in pairs.csv says the other venue's outcome 0 is
                                Polymarket's outcome 1.
Rows are appended as gzip members every flush_s; pandas.read_csv reads the file whole.
A pair whose other-venue book fails MAX_CONSEC_ERRORS times in a row (e.g. a finished game the venue
closed while Polymarket's end date is later) is dropped.
"""
import argparse
import csv
import gzip
import json
import queue
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from kbt.xvenue import limitless, match, myriad, polymarket, predictfun, survey
from kbt.xvenue.http import cfg, xcfg
from kbt.xvenue.models import iso_to_ms

# other venue -> function returning that market's books
BOOK_FETCH = {"limitless": lambda m: [limitless.get_book(m, 0)],
              "predictfun": lambda m: [predictfun.get_book(m, 0)],
              "myriad": lambda m: [myriad.get_book(m, 0), myriad.get_book(m, 1)]}
MYRIAD_SPORTS_TOPICS = {"Sports", "Esports"}
MAX_CONSEC_ERRORS = 10
PAIR_COLS = ["pair_id", "first_seen_ms", "family", "recurrence", "tier", "relation", "flip", "fast",
             "pm_market", "pm_slug", "pm_token_0", "pm_token_1", "pm_outcomes", "pm_open_ms", "pm_close_ms",
             "pm_created_ms", "pm_fee", "venue", "market", "slug", "series", "outcomes", "open_ms", "close_ms",
             "created_ms", "fee", "issues"]


def rcfg():
    return xcfg().recorder


def default_out_dir():
    return cfg().paths.raw_dir.parent / "xvenue" / "books"


def now_ms():
    return int(time.time() * 1000)


def utc_date(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


# ---------- rows ----------

def book_cols(levels):
    cols = ["recv_ms", "req_ms", "venue_ts_ms", "pair_id", "venue", "market_id", "outcome", "n_bids", "n_asks"]
    for side in ("bid", "ask"):
        for i in range(1, levels + 1):
            cols += [f"{side}_px_{i}", f"{side}_sz_{i}"]
    return cols


def book_row(book, pair_id, req_ms, recv_ms, levels):
    r = {"recv_ms": recv_ms, "req_ms": req_ms, "venue_ts_ms": book.ts_ms, "pair_id": pair_id,
         "venue": book.venue, "market_id": book.market_id, "outcome": book.outcome,
         "n_bids": len(book.bids), "n_asks": len(book.asks)}
    for side, lv in (("bid", book.bids), ("ask", book.asks)):
        for i in range(levels):
            px, sz = lv[i] if i < len(lv) else (None, None)
            r[f"{side}_px_{i + 1}"] = px
            r[f"{side}_sz_{i + 1}"] = sz
    return r


def _created(m):
    return iso_to_ms(m.raw.get("createdAt")) if m.raw else None


def pair_row(w, seen_ms):
    p = w.pair
    fam, rec = survey.family(p)
    pm, o = p.pm, p.other
    return {"pair_id": w.pair_id, "first_seen_ms": seen_ms, "family": fam, "recurrence": rec, "tier": w.tier,
            "relation": p.relation, "flip": p.flip, "fast": w.fast,
            "pm_market": pm.market_id, "pm_slug": pm.slug,
            "pm_token_0": (pm.token_ids + [None, None])[0], "pm_token_1": (pm.token_ids + [None, None])[1],
            "pm_outcomes": json.dumps(pm.outcomes), "pm_open_ms": pm.open_ts_ms, "pm_close_ms": pm.close_ts_ms,
            "pm_created_ms": _created(pm), "pm_fee": json.dumps(pm.fee, default=str),
            "venue": o.venue, "market": o.market_id, "slug": o.slug, "series": o.series,
            "outcomes": json.dumps(o.outcomes), "open_ms": o.open_ts_ms, "close_ms": o.close_ts_ms,
            "created_ms": _created(o), "fee": json.dumps(o.fee, default=str), "issues": "; ".join(p.issues)}


# ---------- watch list ----------

def duration_s(p):
    op, cl = p.pm.open_ts_ms, p.pm.close_ts_ms
    return (cl - op) / 1000 if op and cl else None


@dataclass
class Watch:
    pair: match.Pair
    tier: str
    fast: bool
    next_due: float = 0.0          # epoch seconds
    polls: int = 0
    errors: int = 0
    consec_errors: int = 0         # other-venue book failures in a row

    @property
    def pair_id(self):
        return f"{self.pair.other.venue}:{self.pair.other.market_id}"

    @property
    def close_ms(self):
        closes = [c for c in (self.pair.pm.close_ts_ms, self.pair.other.close_ts_ms) if c]
        return max(closes) if closes else None

    def done(self, now_s):
        return self.close_ms is not None and now_s * 1000 >= self.close_ms

    def live(self, now_s, pre_open_s):
        if self.done(now_s):
            return False
        op = self.pair.pm.open_ts_ms
        return not (self.fast and op and now_s * 1000 < op - pre_open_s * 1000)


def is_myriad_sports(m):
    return m.venue == "myriad" and bool(MYRIAD_SPORTS_TOPICS & set(m.raw.get("topics") or []))


def target_tier(pair):
    """survey.tier, except Myriad sports pairs, which are 'myriad-sports' unless they outright mismatch."""
    t = survey.tier(pair)
    if is_myriad_sports(pair.other) and t != "C":
        return "myriad-sports"
    return t


def make_watch(pair, tier_, rc):
    """Short price windows (5m/15m/hourly) are fast. Games are not: Polymarket's window for a game runs from
    kickoff, but it trades for days before, so it is polled slowly from listing to close."""
    d = duration_s(pair)
    fast = (d is not None and d <= rc.fast_max_duration_s and not survey.is_sports(pair)
            and not is_myriad_sports(pair.other))
    return Watch(pair, tier_, fast=fast)


# ---------- writer ----------

class Writer:
    """Buffers book rows and appends them to <root>/<UTC date>/books.csv.gz; pairs go to <root>/pairs.csv."""

    def __init__(self, root, levels):
        self.root = Path(root)
        self.cols = book_cols(levels)
        self.buf = []
        self.pairs_path = self.root / "pairs.csv"
        self.known = set()
        if self.pairs_path.exists():
            with open(self.pairs_path, newline="", encoding="utf-8") as f:
                self.known = {r["pair_id"] for r in csv.DictReader(f)}

    def add_rows(self, rows):
        self.buf.extend(rows)

    def add_pair(self, row):
        if row["pair_id"] in self.known:
            return False
        self.root.mkdir(parents=True, exist_ok=True)
        new = not self.pairs_path.exists() or self.pairs_path.stat().st_size == 0
        with open(self.pairs_path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, PAIR_COLS)
            if new:
                w.writeheader()
            w.writerow(row)
        self.known.add(row["pair_id"])
        return True

    def path_for(self, date):
        return self.root / date / "books.csv.gz"

    def flush(self):
        rows, self.buf = self.buf, []
        by_date = {}
        for r in rows:
            by_date.setdefault(utc_date(r["recv_ms"]), []).append(r)
        for date, rs in by_date.items():
            path = self.path_for(date)
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists() or path.stat().st_size == 0
            with gzip.open(path, "at", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, self.cols)
                if new:
                    w.writeheader()
                w.writerows(rs)
        return len(rows)


# ---------- recorder ----------

def _timed(fn, *args):
    req = now_ms()
    out = fn(*args)
    return out, req, now_ms()


class Recorder:
    def __init__(self, out_dir=None, rc=None, log=print, tiers=None):
        self.rc = rc or rcfg()
        self.tiers = tuple(tiers or self.rc.tiers)
        self.log = log or (lambda *_: None)
        self.writer = Writer(out_dir or default_out_dir(), self.rc.levels)
        self.watches = {}                  # pair_id -> Watch (main thread)
        self.pending = queue.Queue()       # Watches found by discovery, added by the main thread
        self.seen = set()                  # market keys already matched (discovery thread)
        self.fast_series = set()           # Limitless stableSlugs of short target series (discovery thread)
        self.stats = Counter()
        self._last_err = None
        self.pool = ThreadPoolExecutor(max_workers=self.rc.batch * len(BOOK_FETCH) + 1)
        self.predictfun_on = predictfun.has_key()
        if self.predictfun_on:
            predictfun.set_network("mainnet")

    # --- discovery (runs in its own thread, or inline with --once) ---

    def list_markets(self):
        out = []
        for tt in ("clob", "group"):          # amm markets have no order book
            out += list(limitless.iter_markets(trade_type=tt))
        if self.predictfun_on:
            out += list(predictfun.iter_markets(status="OPEN"))
        if "myriad-sports" in self.tiers:
            out += [m for m in myriad.iter_markets(state="open", trading_model="ob") if is_myriad_sports(m)]
        return out

    def consider(self, markets, resolver):
        """Match markets not seen before; queue the ones in a target tier. Returns how many were queued."""
        now = now_ms()
        n = 0
        for m in markets:
            key = f"{m.venue}:{m.market_id}"
            if key in self.seen:
                continue
            if m.close_ts_ms and m.close_ts_ms <= now:
                self.seen.add(key)
                continue
            try:
                p = match.match_market(m, resolver, search=is_myriad_sports(m))
            except Exception as e:           # a transient API error: try again on the next refresh
                self.stats["match_errors"] += 1
                self._last_err = f"{key}: {e}"
                continue
            self.seen.add(key)
            if p is None:
                continue
            t = target_tier(p)
            if t not in self.tiers:
                continue
            w = make_watch(p, t, self.rc)
            if w.fast and m.venue == "limitless" and m.series:
                self.fast_series.add(m.series)
            self.pending.put(w)
            n += 1
        return n

    def refresh_fast(self, resolver):
        ms = []
        for s in sorted(self.fast_series):
            try:
                ms.append(limitless.get_market(s))
            except Exception:
                self.stats["fast_refresh_errors"] += 1
        return self.consider(ms, resolver)

    def discovery_loop(self, stop):
        resolver, last_full, last_fast = None, float("-inf"), float("-inf")
        while not stop.is_set():
            now = time.time()
            try:
                if now - last_full >= self.rc.refresh_s:
                    resolver = match.Resolver()
                    t0 = time.time()
                    n = self.consider(self.list_markets(), resolver)
                    self.log(f"[discovery] full refresh: {n} new target pairs ({time.time() - t0:.0f}s)")
                    last_full = now
                elif now - last_fast >= self.rc.fast_refresh_s:
                    n = self.refresh_fast(resolver)
                    if n:
                        self.log(f"[discovery] {n} new short-series pairs")
                    last_fast = now
            except Exception as e:
                self.log(f"[discovery] error: {e}")
                last_full = last_fast = now - self.rc.refresh_s + 30    # retry in 30 s
            stop.wait(1.0)

    # --- main thread ---

    def drain(self):
        added = []
        while True:
            try:
                w = self.pending.get_nowait()
            except queue.Empty:
                break
            if w.pair_id in self.watches:
                continue
            self.watches[w.pair_id] = w
            self.writer.add_pair(pair_row(w, now_ms()))
            added.append(w)
        return added

    def prune(self, now_s):
        gone = [k for k, w in self.watches.items() if w.done(now_s) or w.consec_errors >= MAX_CONSEC_ERRORS]
        for k in gone:
            del self.watches[k]
        return gone

    def due(self, now_s, limit=None):
        """Due, live watches: fast ones first (a backlog of slow pairs must not delay them), then oldest due."""
        ws = sorted((w for w in self.watches.values()
                     if w.next_due <= now_s and w.live(now_s, self.rc.pre_open_s)),
                    key=lambda w: (not w.fast, w.next_due))
        return ws[:limit] if limit else ws

    def next_batch(self, now_s):
        """Up to `batch` due watches per other venue, so every venue works at its own rate in parallel."""
        out, per = [], Counter()
        for w in self.due(now_s):
            v = w.pair.other.venue
            if per[v] < self.rc.batch:
                per[v] += 1
                out.append(w)
        return out

    def interval(self, w):
        return self.rc.fast_interval_s if w.fast else self.rc.slow_interval_s

    def poll(self, ws):
        """Fetch both venues' books for these watches in parallel; return the rows."""
        start = time.time()
        lv = self.rc.levels
        pms = list({w.pair.pm.market_id: w.pair.pm for w in ws}.values())
        f_pm = self.pool.submit(_timed, polymarket.get_books, pms)
        f_other = {self.pool.submit(_timed, BOOK_FETCH[w.pair.other.venue], w.pair.other): w for w in ws}
        rows = []
        try:
            books, req, recv = f_pm.result()
            by_market = {}
            for b in books:
                by_market.setdefault(b.market_id, []).append(b)
            for w in ws:
                for b in by_market.get(w.pair.pm.market_id, []):
                    rows.append(book_row(b, w.pair_id, req, recv, lv))
        except Exception as e:
            self.stats["pm_errors"] += 1
            self._last_err = f"polymarket: {e}"
            for w in ws:
                w.errors += 1
        for f, w in f_other.items():
            try:
                books, req, recv = f.result()
                rows += [book_row(b, w.pair_id, req, recv, lv) for b in books]
                w.consec_errors = 0
            except Exception as e:
                self.stats[f"{w.pair.other.venue}_errors"] += 1
                self._last_err = f"{w.pair_id}: {e}"
                w.errors += 1
                w.consec_errors += 1
        for w in ws:
            self.stats["lag_s_sum"] += max(0.0, start - w.next_due) if w.next_due else 0.0
            self.stats["polls"] += 1
            w.polls += 1
            w.next_due = start + self.interval(w)
        self.stats["rows"] += len(rows)
        return rows

    def status(self, now_s, window_s):
        live = [w for w in self.watches.values() if w.live(now_s, self.rc.pre_open_s)]
        fast = sum(w.fast for w in live)
        polls = self.stats["polls"]
        lag = self.stats["lag_s_sum"] / polls if polls else 0.0
        errs = {k: v for k, v in self.stats.items() if k.endswith("errors")}
        msg = (f"[{datetime.now(timezone.utc):%H:%M:%S}] watching {len(self.watches)} pairs, live {len(live)} "
               f"({fast} fast, {len(live) - fast} slow); last {window_s:.0f}s: {polls} polls, "
               f"{self.stats['rows']} rows, mean lag {lag:.1f}s" + (f", errors {errs}" if errs else ""))
        if errs and self._last_err:
            msg += f"; last: {self._last_err[:160]}"
        self.stats.clear()
        return msg

    def run(self, duration_s=None, once=False, status_every_s=60):
        if not self.predictfun_on:
            self.log("predict.fun: no PREDICT_FUN_API_KEY, recording Limitless pairs only (testnet books are not real)")
        try:
            if once:
                resolver = match.Resolver()
                self.consider(self.list_markets(), resolver)
                self.drain()
                ws = self.due(time.time())
                self.log(f"{len(self.watches)} target pairs, {len(ws)} live; polling each once")
                for k in range(0, len(ws), self.rc.batch):
                    self.writer.add_rows(self.poll(ws[k:k + self.rc.batch]))
                n = self.writer.flush()
                self.log(self.status(time.time(), 0) + f"; wrote {n} rows to {self.writer.root}")
                return
            self._loop(duration_s, status_every_s)
        finally:
            self.writer.flush()
            self.pool.shutdown(wait=False)

    def _loop(self, duration_s, status_every_s):
        stop = threading.Event()
        threading.Thread(target=self.discovery_loop, args=(stop,), daemon=True, name="discovery").start()
        t0 = time.time()
        last_flush = last_status = t0
        self.log(f"recording to {self.writer.root} (Ctrl+C to stop)")
        try:
            while True:
                now = time.time()
                if duration_s and now - t0 >= duration_s:
                    break
                added = self.drain()
                if added:
                    shown = ", ".join(w.pair_id for w in added[:3]) + (" ..." if len(added) > 3 else "")
                    self.log(f"+{len(added)} pairs ({sum(w.fast for w in added)} fast): {shown}")
                self.prune(now)
                ws = self.next_batch(now)
                if ws:
                    self.writer.add_rows(self.poll(ws))
                else:
                    time.sleep(0.2)
                if now - last_flush >= self.rc.flush_s:
                    self.writer.flush()
                    last_flush = now
                if now - last_status >= status_every_s:
                    self.log(self.status(now, now - last_status))
                    last_status = now
        except KeyboardInterrupt:
            self.log("stopping")
        finally:
            stop.set()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--duration", type=float, help="seconds to run (default: until Ctrl+C)")
    ap.add_argument("--once", action="store_true", help="poll every live pair once and exit")
    ap.add_argument("--out", type=Path, help="output folder (default data/xvenue/books)")
    ap.add_argument("--tiers", help="comma-separated tiers (default from config.yaml)")
    a = ap.parse_args(argv)
    tiers = [t.strip() for t in a.tiers.split(",")] if a.tiers else None
    Recorder(a.out, tiers=tiers).run(a.duration, a.once)


if __name__ == "__main__":
    main()
