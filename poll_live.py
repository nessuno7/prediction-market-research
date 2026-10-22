"""Poll the live Kalshi 15-minute Bitcoin market through the public REST API.

No API key needed. Always follows the currently open KXBTC15M market and rolls
over to the next one at close.

Output, in data/poll/<UTC date>/:
  top_of_book.csv   every order-book poll: best yes bid/ask, sizes, mid,
                    seconds left until close, BTC target price
  book_changes.csv  order-book changes between consecutive polls, per price level
                    (kind=snapshot: full book on first poll of a market;
                     kind=change: level qty changed -> new orders / cancels / fills)
  trades.csv        every executed trade, exact Kalshi timestamp, no gaps
  market.csv        market fields: last price, bid/ask, volume, OI, BTC target price
  btc_trades.csv    every Coinbase BTC-USD trade (live WebSocket, microsecond
                    timestamps), tagged with the Kalshi market open at that moment,
                    seconds left and distance to the target price

seconds_left = market close time minus the row's timestamp (receive time, or
the trade's own time for trades).

Kalshi's public API has no live BTC price; the only BTC value it exposes is the
target price (floor_strike), set from the CF Benchmarks index when a market opens.
The live price comes from Coinbase, one of the exchanges in that index (a close
proxy, not the exact settlement value). Coinbase doesn't count toward Kalshi's
rate limit. Disable it with --no-btc.

Kalshi's public API rate-limits at ~10 requests/s per IP (measured with
rate_limit_test.py), so all requests share a limiter capped at --max-rps.

  python poll_live.py                       # book 5/s, trades 2/s, market 0.5/s
  python poll_live.py --book-hz 8 --trades-hz 1
"""

import argparse
import csv
import json
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
from websockets.sync.client import connect as ws_connect

BASE = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
COINBASE_REST = "https://api.exchange.coinbase.com"
SERIES = "KXBTC15M"
ROOT = Path(__file__).parent

FIELDS = {
    "top_of_book": ["req_ts_ms", "recv_ts_ms", "ticker", "seconds_left", "target_price", "yes_bid", "yes_bid_size", "yes_ask", "yes_ask_size",
                    "mid", "spread", "yes_levels", "no_levels"],
    "book_changes": ["recv_ts_ms", "ticker", "kind", "side", "price", "qty_before", "qty_after", "change"],
    "trades": ["recv_ts_ms", "created_time", "ticker", "seconds_left", "trade_id", "yes_price", "no_price", "count",
               "taker_side", "taker_outcome_side", "taker_book_side", "is_block_trade"],
    "market": ["req_ts_ms", "recv_ts_ms", "ticker", "seconds_left", "status", "floor_strike", "last_price", "yes_bid", "yes_ask",
               "yes_bid_size", "yes_ask_size", "volume", "open_interest", "updated_time"],
    "btc_trades": ["recv_ts_ms", "time", "trade_id", "price", "size", "taker_side", "source",
                   "kalshi_ticker", "seconds_left", "target_price", "diff_to_target"],
}


# ---------------------------------------------------------------- clock
# All timestamps use server time, not this PC's clock, which may be wrong
# (picking the "current" market from a skewed clock silently polls the wrong one).

clock_offset = 0.0  # seconds to add to time.time()


def now():
    return time.time() + clock_offset


def now_ms():
    return int(now() * 1000)


def sync_clock():
    """Set clock_offset from Coinbase's time endpoint (ms precision), falling
    back to Kalshi's HTTP Date header (1 s precision)."""
    global clock_offset
    try:
        t0 = time.time()
        r = requests.get(f"{COINBASE_REST}/time", timeout=5)
        t1 = time.time()
        r.raise_for_status()
        offset = r.json()["epoch"] - (t0 + t1) / 2
    except (requests.RequestException, KeyError, ValueError):
        try:
            t0 = time.time()
            r = requests.head(f"{BASE}/exchange/status", timeout=5)
            t1 = time.time()
            offset = parsedate_to_datetime(r.headers["Date"]).timestamp() + 0.5 - (t0 + t1) / 2
        except (requests.RequestException, KeyError, ValueError) as e:
            print(f"[clock] sync failed, keeping offset {clock_offset:+.3f}s: {e!r}")
            return
    if abs(offset) > 2 and abs(offset - clock_offset) > 1:
        print(f"[clock] this PC's clock is off by {-offset:+.1f}s; correcting all timestamps")
    clock_offset = offset


def iso_to_ts(s):
    """Whole-second Unix time. Parses only YYYY-MM-DDTHH:MM:SS, since Kalshi's
    fractional seconds vary in length and Python 3.10 rejects some of them."""
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def iso_to_ts_precise(s):
    """Unix time with fractional seconds, for any number of fraction digits."""
    whole = iso_to_ts(s)
    frac = s[19:].rstrip("Z").split("+")[0]
    return whole + (float(frac) if frac.startswith(".") and len(frac) > 1 else 0.0)


# ---------------------------------------------------------------- http

class Client:
    """requests.Session behind a token-bucket limiter, with 429 backoff."""

    def __init__(self, max_rps):
        self.s = requests.Session()
        self.rate = max_rps
        self.tokens = max_rps
        self.last = time.monotonic()
        self.n_requests = 0
        self.n_429 = 0
        self.n_errors = 0

    def _acquire(self):
        while True:
            t = time.monotonic()
            self.tokens = min(self.rate, self.tokens + (t - self.last) * self.rate)
            self.last = t
            if self.tokens >= 1:
                self.tokens -= 1
                return
            time.sleep((1 - self.tokens) / self.rate)

    def get(self, path, params=None):
        """Returns (json or None, req_ts_ms, recv_ts_ms)."""
        for attempt in range(5):
            self._acquire()
            req = now_ms()
            try:
                r = self.s.get(BASE + path, params=params, timeout=10)
            except requests.RequestException as e:
                self.n_errors += 1
                print(f"[warn] {path}: {e!r}")
                time.sleep(0.5 * (attempt + 1))
                continue
            recv = now_ms()
            self.n_requests += 1
            if r.status_code == 429:
                self.n_429 += 1
                time.sleep(1.0 * (attempt + 1))
                continue
            if r.status_code >= 500:
                self.n_errors += 1
                time.sleep(0.5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json(), req, recv
        return None, None, None


# ---------------------------------------------------------------- output

class Writer:
    """CSV writers per UTC day under data/poll/<date>/."""

    def __init__(self, base):
        self.base = Path(base)
        self.day = None
        self.files, self.writers = {}, {}
        self.lock = threading.Lock()  # the Kalshi loop and Coinbase thread both write

    def row(self, name, row):
        with self.lock:
            self._row(name, row)

    def _row(self, name, row):
        day = datetime.fromtimestamp(now(), timezone.utc).strftime("%Y-%m-%d")
        if day != self.day:
            self._close()
            self.day = day
            folder = self.base / day
            folder.mkdir(parents=True, exist_ok=True)
            for n, fields in FIELDS.items():
                path = folder / f"{n}.csv"
                new = not path.exists()
                f = open(path, "a", newline="", encoding="utf-8")
                w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                if new:
                    w.writeheader()
                self.files[n], self.writers[n] = f, w
        self.writers[name].writerow(row)

    def flush(self):
        with self.lock:
            for f in self.files.values():
                f.flush()

    def close(self):
        with self.lock:
            self._close()

    def _close(self):
        for f in self.files.values():
            f.close()
        self.files, self.writers = {}, {}


# ---------------------------------------------------------------- coinbase btc price

class CoinbaseFeed(threading.Thread):
    """Records every Coinbase BTC-USD trade from the public WebSocket.

    Trade ids are sequential, so a gap (e.g. after a reconnect) is detected and
    filled from the REST trades endpoint (source=rest instead of ws).
    """

    def __init__(self, writer):
        super().__init__(daemon=True)
        self.out = writer
        self.market = None  # current MarketPoller, set by the main loop
        self.last_id = None
        self.last_price = None
        self.n_trades = 0
        self.n_filled = 0
        self.n_reconnects = 0

    def write(self, recv, t, source):
        price = float(t["price"])
        m = self.market
        target = float(m.target_price) if m and m.target_price is not None else None
        self.out.row("btc_trades", {
            "recv_ts_ms": recv, "time": t["time"], "trade_id": t["trade_id"], "price": t["price"],
            "size": t["size"],
            # Coinbase's "side" is the maker's side; the taker did the opposite.
            "taker_side": "sell" if t["side"] == "buy" else "buy",
            "source": source,
            "kalshi_ticker": m.ticker if m else None,
            "seconds_left": round(m.close_ts - iso_to_ts_precise(t["time"]), 6) if m else None,
            "target_price": target,
            "diff_to_target": round(price - target, 2) if target is not None else None,
        })
        self.last_id = t["trade_id"]
        self.last_price = price
        self.n_trades += 1

    def fill_gap(self, upto_id):
        """Fetch trades with last_id < id < upto_id from REST (newest first, 1000/page)."""
        missing, after = [], upto_id
        while after - 1 > self.last_id:
            try:
                r = requests.get(f"{COINBASE_REST}/products/BTC-USD/trades",
                                 params={"after": after, "limit": 1000}, timeout=10)
                r.raise_for_status()
            except requests.RequestException as e:
                print(f"[btc] gap fill failed ({upto_id - self.last_id - 1} trades lost): {e!r}")
                return
            page = r.json()
            if not page:
                break
            missing += [t for t in page if t["trade_id"] > self.last_id]
            after = page[-1]["trade_id"]
            if len(missing) > 50_000:
                print(f"[btc] gap too large, filled the newest {len(missing)} trades only")
                break
        recv = now_ms()
        for t in sorted(missing, key=lambda t: t["trade_id"]):
            self.write(recv, t, "rest")
        self.n_filled += len(missing)

    def run(self):
        sub = {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]}
        while True:
            try:
                with ws_connect(COINBASE_WS, max_size=None, open_timeout=10) as ws:
                    ws.send(json.dumps(sub))
                    for raw in ws:
                        recv = now_ms()
                        t = json.loads(raw)
                        if t.get("type") not in ("match", "last_match"):
                            continue
                        if self.last_id is not None:
                            if t["trade_id"] <= self.last_id:
                                continue  # duplicate (e.g. last_match after reconnect)
                            if t["trade_id"] > self.last_id + 1:
                                self.fill_gap(t["trade_id"])
                        self.write(recv, t, "ws")
            except Exception as e:  # keep the price feed alive no matter what
                self.n_reconnects += 1
                print(f"[btc] connection lost: {e!r}; reconnecting")
                time.sleep(1)


# ---------------------------------------------------------------- market state

class MarketPoller:
    def __init__(self, client, writer, ticker, open_ts, close_ts, backfill):
        self.c, self.out = client, writer
        self.ticker, self.open_ts, self.close_ts = ticker, open_ts, close_ts
        self.book = None  # {(side, price_str): qty_float}
        self.seen_trades = set()
        # trades with created_time >= this (unix s) are fetched next poll
        self.trades_since = int(open_ts if backfill else now()) - 1
        self.target_price = None  # floor_strike, filled in by poll_market
        self.n_trades = 0
        self.n_changes = 0

    def seconds_left(self, ts_ms):
        return round(self.close_ts - ts_ms / 1000, 3)

    def poll_book(self):
        data, req, recv = self.c.get(f"/markets/{self.ticker}/orderbook")
        if data is None:
            return
        ob = data.get("orderbook_fp") or {}
        book = {}
        for side in ("yes", "no"):
            for price, qty in ob.get(f"{side}_dollars") or []:
                book[(side, price)] = float(qty)

        # Top of book. Kalshi lists bids only: a NO bid at p is a YES ask at 1-p.
        yes = [(float(p), q) for (s, p), q in book.items() if s == "yes"]
        no = [(float(p), q) for (s, p), q in book.items() if s == "no"]
        bid = max(yes) if yes else (None, None)
        best_no = max(no) if no else (None, None)
        ask = (round(1 - best_no[0], 4), best_no[1]) if no else (None, None)
        mid = round((bid[0] + ask[0]) / 2, 5) if yes and no else None
        self.out.row("top_of_book", {
            "req_ts_ms": req, "recv_ts_ms": recv, "ticker": self.ticker,
            "seconds_left": self.seconds_left(recv), "target_price": self.target_price,
            "yes_bid": bid[0], "yes_bid_size": bid[1], "yes_ask": ask[0], "yes_ask_size": ask[1],
            "mid": mid, "spread": round(ask[0] - bid[0], 4) if mid is not None else None,
            "yes_levels": len(yes), "no_levels": len(no),
        })

        # Level-by-level diff against the previous poll.
        if self.book is None:
            for (side, price), qty in sorted(book.items()):
                self.out.row("book_changes", {"recv_ts_ms": recv, "ticker": self.ticker, "kind": "snapshot",
                                              "side": side, "price": price, "qty_before": 0, "qty_after": qty,
                                              "change": qty})
        else:
            for key in sorted(self.book.keys() | book.keys()):
                before, after = self.book.get(key, 0.0), book.get(key, 0.0)
                if before != after:
                    self.n_changes += 1
                    self.out.row("book_changes", {"recv_ts_ms": recv, "ticker": self.ticker, "kind": "change",
                                                  "side": key[0], "price": key[1], "qty_before": before,
                                                  "qty_after": after, "change": round(after - before, 2)})
        self.book = book

    def poll_trades(self):
        """Fetch all trades since the last poll (paginating if needed)."""
        cursor, newest = None, self.trades_since
        while True:
            params = {"ticker": self.ticker, "min_ts": self.trades_since, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            data, _, recv = self.c.get("/markets/trades", params)
            if data is None:
                return
            for t in data.get("trades") or []:
                if t["trade_id"] in self.seen_trades:
                    continue
                self.seen_trades.add(t["trade_id"])
                self.n_trades += 1
                newest = max(newest, int(iso_to_ts(t["created_time"])))
                self.out.row("trades", {
                    "recv_ts_ms": recv, "created_time": t["created_time"], "ticker": t["ticker"],
                    "seconds_left": round(self.close_ts - iso_to_ts_precise(t["created_time"]), 6),
                    "trade_id": t["trade_id"], "yes_price": t.get("yes_price_dollars"),
                    "no_price": t.get("no_price_dollars"), "count": t.get("count_fp"),
                    "taker_side": t.get("taker_side"), "taker_outcome_side": t.get("taker_outcome_side"),
                    "taker_book_side": t.get("taker_book_side"), "is_block_trade": t.get("is_block_trade"),
                })
            cursor = data.get("cursor")
            if not cursor or not data.get("trades"):
                break
        # Re-query from 1s before the newest trade seen; seen_trades removes duplicates.
        self.trades_since = max(self.trades_since, newest - 1)

    def poll_market(self):
        data, req, recv = self.c.get(f"/markets/{self.ticker}")
        if data is None:
            return
        m = data["market"]
        if m.get("floor_strike") is not None:
            self.target_price = m["floor_strike"]
        self.out.row("market", {
            "req_ts_ms": req, "recv_ts_ms": recv, "ticker": self.ticker,
            "seconds_left": self.seconds_left(recv), "status": m.get("status"),
            "floor_strike": m.get("floor_strike"), "last_price": m.get("last_price_dollars"),
            "yes_bid": m.get("yes_bid_dollars"), "yes_ask": m.get("yes_ask_dollars"),
            "yes_bid_size": m.get("yes_bid_size_fp"), "yes_ask_size": m.get("yes_ask_size_fp"),
            "volume": m.get("volume_fp"), "open_interest": m.get("open_interest_fp"),
            "updated_time": m.get("updated_time"),
        })


def current_market(client):
    t = now()
    data, _, _ = client.get("/markets", {"series_ticker": SERIES, "min_close_ts": int(t),
                                         "max_close_ts": int(t) + 1800, "limit": 20})
    for m in (data or {}).get("markets", []):
        o, c = iso_to_ts(m["open_time"]), iso_to_ts(m["close_time"])
        if o <= t < c:
            return m["ticker"], o, c
    return None


# ---------------------------------------------------------------- main loop

def run(args):
    client = Client(args.max_rps)
    writer = Writer(args.out)
    jobs = [("book", 1 / args.book_hz), ("trades", 1 / args.trades_hz), ("market", 1 / args.market_hz)]
    poller = None
    sync_clock()  # before any timestamps are written
    btc = None
    if args.btc:
        btc = CoinbaseFeed(writer)
        btc.start()
    last_report = last_flush = last_sync = time.monotonic()
    stats0 = (0, 0, 0)

    print(f"Polling {SERIES}: book {args.book_hz}/s, trades {args.trades_hz}/s, market {args.market_hz}/s "
          f"(cap {args.max_rps} req/s) -> {args.out}")
    try:
        while True:
            # Roll over to the open market.
            if poller is None or now() >= poller.close_ts:
                if poller is not None:
                    poller.poll_trades()  # catch the last trades of the closing market
                    print(f"[closed] {poller.ticker}: {poller.n_trades} trades, {poller.n_changes} book changes")
                found = current_market(client)
                if not found:
                    time.sleep(1)
                    continue
                poller = MarketPoller(client, writer, *found, backfill=args.backfill)
                poller.poll_market()  # sets target_price before the first book row
                if btc:
                    btc.market = poller
                due = {name: time.monotonic() for name, _ in jobs}
                due["market"] += 1 / args.market_hz
                print(f"[market] {poller.ticker}  open {datetime.fromtimestamp(poller.open_ts):%H:%M}"
                      f" -> close {datetime.fromtimestamp(poller.close_ts):%H:%M}")

            # Run whichever job is due next.
            name, period = min(jobs, key=lambda j: due[j[0]])
            wait = due[name] - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            getattr(poller, f"poll_{name}")()
            due[name] = max(due[name] + period, time.monotonic())  # don't burst to catch up

            if time.monotonic() - last_sync >= 600:  # PC clocks drift; re-measure the offset
                sync_clock()
                last_sync = time.monotonic()

            if time.monotonic() - last_flush >= 5:  # limit data lost if the process is killed
                writer.flush()
                last_flush = time.monotonic()

            if time.monotonic() - last_report >= 60:
                n, r429, err = client.n_requests, client.n_429, client.n_errors
                dt = time.monotonic() - last_report
                print(f"[{datetime.fromtimestamp(now()):%H:%M:%S}] {(n - stats0[0]) / dt:.1f} req/s, 429s={r429 - stats0[1]}, "
                      f"errors={err - stats0[2]} | {poller.ticker}: {poller.n_trades} trades, "
                      f"{poller.n_changes} book changes so far")
                if btc:
                    print(f"           BTC ${btc.last_price or 0:,.2f} | {btc.n_trades} Coinbase trades "
                          f"({btc.n_filled} gap-filled, {btc.n_reconnects} reconnects)")
                stats0, last_report = (n, r429, err), time.monotonic()
    except KeyboardInterrupt:
        pass
    finally:
        writer.close()
        print("Stopped.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--book-hz", type=float, default=5, help="order book polls per second")
    ap.add_argument("--trades-hz", type=float, default=2, help="trade polls per second")
    ap.add_argument("--market-hz", type=float, default=0.5, help="market info polls per second")
    ap.add_argument("--max-rps", type=float, default=9, help="hard cap on total requests/second")
    ap.add_argument("--backfill", action="store_true",
                    help="also fetch trades from before the poller started (pauses book polling for a few seconds per market)")
    ap.add_argument("--no-btc", dest="btc", action="store_false", help="don't record the Coinbase BTC price")
    ap.add_argument("--out", default=str(ROOT / "data" / "poll"))
    args = ap.parse_args()
    total = args.book_hz + args.trades_hz + args.market_hz
    if total > args.max_rps:
        print(f"[note] requested {total:.1f} req/s exceeds cap {args.max_rps}; polls will be slowed to fit")
    run(args)


if __name__ == "__main__":
    main()
