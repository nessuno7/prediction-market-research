"""Record live Kalshi 15-minute Bitcoin market data over the WebSocket.

Subscribes to the active KXBTC15M market (and the next one shortly before it
opens) and records every message, so nothing is aggregated away:

  orderbook.csv   every order-book change: a full snapshot on subscribe, then
                  each delta (new order / cancel / fill at a price level)
  trades.jsonl    every executed trade (share price changes)
  ticker.jsonl    every ticker update (best bid/ask, last price, volume, ...)
  brti.csv        CF Benchmarks BRTI (the index markets settle on), straight
                  from Kalshi: channel=5hz rows ~5/s; channel=1hz rows 1/s with
                  the trailing 60s average and, in the last minute before each
                  quarter hour, the running settlement average (settle_avg)
  markets.csv     one row per market once settled: strike (floor_strike),
                  settlement value (expiration_value), result, volume
  other.jsonl     any other message type, kept raw so nothing is lost

Files go in data/live/<UTC date>/, gzipped except markets.csv (pandas reads .gz directly). Every row has recv_ts_ms (local receive time,
Unix ms) next to Kalshi's own timestamps.

Credentials are read from .env (KALSHI_API_KEY_ID, KALSHI_PRIVATE_KEY or _PATH).

  python record_live.py --check   # verify the API key on live market data, then exit
  python record_live.py           # record until Ctrl+C
"""

import argparse
import asyncio
import base64
import csv
import gzip
import io
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import requests
import websockets
from Crypto.Hash import SHA256
from Crypto.PublicKey import ECC, RSA
from Crypto.Signature import eddsa, pss
from dotenv import load_dotenv

HOST = "https://api.elections.kalshi.com"
REST_PREFIX = "/trade-api/v2"
WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"
WS_PATH = "/trade-api/ws/v2"
SERIES = "KXBTC15M"
CHANNELS = ["orderbook_delta", "trade", "ticker"]
LEAD_S = 60  # subscribe to the next market this many seconds before it opens
TAIL_S = 30  # keep listening this long after a market closes

BRTI_CHANNELS = ["cfbenchmarks_value", "cfbenchmarks_value_5hz"]
SETTLE_POLL_S = 60

ROOT = Path(__file__).parent
CSV_FIELDS = {
    "orderbook": ["recv_ts_ms", "ts_ms", "sending_ts_ms", "ticker", "kind", "side", "price", "qty", "sid", "seq"],
    "brti": ["recv_ts_ms", "source_ts_ms", "received_at", "channel", "value", "avg_60s", "avg_60s_n",
             "settle_avg", "settle_n", "settle_window_end_ms", "seq"],
    "markets": ["ticker", "open_time", "close_time", "floor_strike", "expiration_value", "result",
                "volume", "open_interest", "settlement_ts"],
}


# ---------------------------------------------------------------- auth

def load_credentials():
    load_dotenv(ROOT / ".env")
    key_id = os.getenv("KALSHI_API_KEY_ID", "").strip()
    key_inline = os.getenv("KALSHI_PRIVATE_KEY", "").strip()
    key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH", "").strip()
    if not key_id or not (key_inline or key_path):
        sys.exit("Set KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY (or KALSHI_PRIVATE_KEY_PATH) in .env")
    if key_inline:
        # Accept a full PEM (real or \n-escaped newlines) or just the base64 body.
        text = key_inline.replace("\\n", "\n")
        if "-----BEGIN" in text:
            return key_id, import_private_key(text)
        return key_id, import_private_key(base64.b64decode("".join(text.split())))
    path = Path(key_path)
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        sys.exit(f"Private key file not found: {path}")
    return key_id, import_private_key(path.read_bytes())


def import_private_key(data):
    """Kalshi keys are Ed25519 (recommended) or RSA; accept either."""
    try:
        return ECC.import_key(data)
    except ValueError:
        return RSA.import_key(data)


def auth_headers(key_id, key, method, path):
    """Kalshi signs `timestamp_ms + METHOD + path` with Ed25519 or RSA-PSS / SHA-256."""
    ts = str(int(time.time() * 1000))
    msg = (ts + method + path).encode()
    if isinstance(key, RSA.RsaKey):
        # PSS defaults: MGF1-SHA256, salt length = digest length (what Kalshi expects)
        sig = pss.new(key).sign(SHA256.new(msg))
    else:
        sig = eddsa.new(key, "rfc8032").sign(msg)
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        "KALSHI-ACCESS-TIMESTAMP": ts,
    }


def check_credentials(key_id, key):
    """Open the authenticated market-data WebSocket and wait for one order-book
    snapshot, so the key is verified without reading anything account-related."""
    now = time.time()
    live = [t for t, opens, closes in upcoming_markets() if opens <= now < closes]
    if not live:
        sys.exit(f"No open {SERIES} market found to test against")
    ticker = live[0]

    async def probe():
        headers = auth_headers(key_id, key, "GET", WS_PATH)
        async with websockets.connect(WS_URL, additional_headers=headers, max_size=None) as ws:
            sub = {"id": 1, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_ticker": ticker}}
            await ws.send(json.dumps(sub))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
                if msg.get("type") == "error":
                    raise RuntimeError(msg)
                if msg.get("type") == "orderbook_snapshot":
                    return msg["msg"]

    try:
        book = asyncio.run(probe())
    except websockets.InvalidStatus as e:
        sys.exit(f"API key check failed: WebSocket returned {e.response.status_code}; check the keys in .env")
    except (asyncio.TimeoutError, RuntimeError, OSError) as e:
        sys.exit(f"API key check failed: {e!r}")
    sides = {k: v for k, v in book.items() if isinstance(v, list)}
    summary = ", ".join(f"{k}: {len(v)} levels, best {v[-1][0]}" for k, v in sides.items() if v)
    print(f"API key OK. {ticker} order book - {summary}")


# ---------------------------------------------------------------- markets

def iso_to_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def upcoming_markets():
    """Markets of the series closing within the next 30 minutes."""
    now = int(time.time())
    params = {"series_ticker": SERIES, "min_close_ts": now - TAIL_S, "max_close_ts": now + 1800, "limit": 20}
    resp = requests.get(HOST + REST_PREFIX + "/markets", params=params, timeout=15)
    resp.raise_for_status()
    return [
        (m["ticker"], iso_to_ts(m["open_time"]), iso_to_ts(m["close_time"]))
        for m in resp.json()["markets"]
    ]


# ---------------------------------------------------------------- output

PLAIN = {"markets"}  # small enough to keep uncompressed; everything else is gzipped


FLUSH_S = 10  # max seconds of data held in memory (lost if the process is killed)


class GzipAppender:
    """Buffers text and appends it as a complete gzip member on flush, so the
    file on disk is always a valid (multi-member) gzip even after a hard kill."""

    def __init__(self, path):
        self.path = path
        self.buf = io.StringIO()

    def write(self, text):
        self.buf.write(text)

    def flush(self):
        data = self.buf.getvalue()
        if data:
            with open(self.path, "ab") as f:
                f.write(gzip.compress(data.encode("utf-8")))
            self.buf = io.StringIO()

    def close(self):
        self.flush()


def open_out(path, newline=None):
    if path.suffix == ".gz":
        return GzipAppender(path)
    return open(path, "a", encoding="utf-8", newline=newline)


class Writer:
    """Appends records to per-UTC-day files under data/live/<date>/."""

    def __init__(self, base):
        self.base = Path(base)
        self.day = None
        self.files = {}
        self.last_flush = time.time()

    def _rotate(self):
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if day == self.day:
            return
        self.close()
        self.day = day
        folder = self.base / day
        folder.mkdir(parents=True, exist_ok=True)
        self.csv = {}
        for name, fields in CSV_FIELDS.items():
            path = folder / (f"{name}.csv" if name in PLAIN else f"{name}.csv.gz")
            new = not path.exists()
            f = open_out(path, newline="")
            self.csv[name] = csv.DictWriter(f, fieldnames=fields)
            if new:
                self.csv[name].writeheader()
            self.files[name] = f
        for name in ("trades", "ticker", "other"):
            self.files[name] = open_out(folder / f"{name}.jsonl.gz")

    def row(self, name, row):
        self._rotate()
        self.csv[name].writerow(row)
        self._maybe_flush()

    def jsonl(self, name, record):
        self._rotate()
        self.files[name].write(json.dumps(record) + "\n")
        self._maybe_flush()

    def _maybe_flush(self):
        if time.time() - self.last_flush >= FLUSH_S:
            self.flush()

    def flush(self):
        for f in self.files.values():
            f.flush()
        self.last_flush = time.time()

    def close(self):
        for f in self.files.values():
            f.close()
        self.files = {}


# ---------------------------------------------------------------- websocket session

class SeqGap(Exception):
    pass


class Session:
    def __init__(self, ws, writer):
        self.ws = ws
        self.out = writer
        self.next_id = 1
        self.cmd_ticker = {}  # command id -> ticker
        self.subs = {}  # ticker -> {"close": ts, "sids": set()}
        # Kalshi merges a second market subscribed on the same channel into the
        # existing sid, so one sid can carry several markets.
        self.sid_tickers = {}  # market-channel sid -> set of tickers on it
        self.last_seq = {}  # orderbook sid -> last seq
        self.counts = Counter()

    async def send(self, cmd, params):
        cid = self.next_id
        self.next_id += 1
        await self.ws.send(json.dumps({"id": cid, "cmd": cmd, "params": params}))
        return cid

    async def schedule(self):
        """Keep subscribed to the current and next market; drop expired ones."""
        while True:
            try:
                markets = await asyncio.to_thread(upcoming_markets)
            except requests.RequestException as e:
                print(f"[warn] market lookup failed: {e}")
                markets = []
            now = time.time()
            for ticker, open_ts, close_ts in markets:
                if ticker not in self.subs and open_ts - LEAD_S <= now < close_ts + TAIL_S:
                    self.subs[ticker] = {"close": close_ts, "sids": set()}
                    cid = await self.send("subscribe", {"channels": CHANNELS, "market_ticker": ticker})
                    self.cmd_ticker[cid] = ticker
                    print(f"[sub] {ticker}")
            for ticker, sub in list(self.subs.items()):
                if now > sub["close"] + TAIL_S:
                    for sid in sorted(sub["sids"]):
                        others = self.sid_tickers.get(sid, set()) - {ticker}
                        if others:
                            # Shared sid: drop only this market, keep the others streaming.
                            await self.send("update_subscription", {
                                "sids": [sid], "market_tickers": [ticker], "action": "delete_markets"})
                            self.sid_tickers[sid] = others
                        else:
                            await self.send("unsubscribe", {"sids": [sid]})
                            self.sid_tickers.pop(sid, None)
                            self.last_seq.pop(sid, None)
                    del self.subs[ticker]
                    print(f"[unsub] {ticker}")
            await asyncio.sleep(5)

    async def subscribe_brti(self):
        for channel in BRTI_CHANNELS:
            await self.send("subscribe", {"channels": [channel], "index_ids": ["BRTI"]})

    async def report(self):
        while True:
            await asyncio.sleep(60)
            self.out.flush()
            summary = ", ".join(f"{k}={v}" for k, v in sorted(self.counts.items()))
            print(f"[{datetime.now():%H:%M:%S}] last 60s: {summary or 'no messages'}")
            self.counts.clear()

    def check_seq(self, data):
        sid, seq = data.get("sid"), data.get("seq")
        if sid is None or seq is None:
            return
        prev = self.last_seq.get(sid)
        if data["type"] == "orderbook_delta" and prev is not None and seq != prev + 1:
            raise SeqGap(f"sid {sid}: seq {prev} -> {seq}")
        self.last_seq[sid] = seq

    def handle(self, data, recv_ms):
        mtype = data.get("type")
        msg = data.get("msg") or {}
        self.counts[mtype] += 1

        if mtype in ("orderbook_snapshot", "orderbook_delta"):
            self.check_seq(data)
            base = {
                "recv_ts_ms": recv_ms,
                "sending_ts_ms": data.get("sending_ts_ms"),
                "ticker": msg.get("market_ticker"),
                "sid": data.get("sid"),
                "seq": data.get("seq"),
            }
            if mtype == "orderbook_snapshot":
                levels = [(side, price, qty) for side in ("yes", "no")
                          for price, qty in msg.get(f"{side}_dollars_fp") or []]
                for side, price, qty in levels:
                    self.out.row("orderbook", {**base, "kind": "snapshot", "side": side, "price": price, "qty": qty,
                                               "ts_ms": data.get("sending_ts_ms")})
                if not levels:
                    # Markets subscribed before they open have an empty book; record the
                    # reset anyway so a replay knows to start this ticker from empty.
                    self.out.row("orderbook", {**base, "kind": "snapshot_empty", "ts_ms": data.get("sending_ts_ms")})
            else:
                self.out.row("orderbook", {**base, "kind": "delta", "side": msg.get("side"),
                                   "price": msg.get("price_dollars"), "qty": msg.get("delta_fp"),
                                   "ts_ms": msg.get("ts_ms")})
        elif mtype in BRTI_CHANNELS:
            raw = json.loads(msg.get("data") or "{}")
            row = {"recv_ts_ms": recv_ms, "received_at": msg.get("received_at"), "seq": data.get("seq"),
                   "source_ts_ms": msg.get("source_ts_ms") or raw.get("time"),
                   "value": msg.get("value_usd") or raw.get("value")}
            if mtype == "cfbenchmarks_value":
                avg = msg.get("avg_60s_data") or {}
                settle = msg.get("last_60s_windowed_average_15min") or {}
                row.update(channel="1hz", avg_60s=avg.get("value"), avg_60s_n=avg.get("window_size"),
                           settle_avg=settle.get("value"), settle_n=settle.get("window_size"),
                           settle_window_end_ms=settle.get("window_end_ts_exclusive"))
            else:
                row["channel"] = "5hz"
            self.out.row("brti", row)
        elif mtype == "trade":
            self.out.jsonl("trades", {"recv_ts_ms": recv_ms, "sid": data.get("sid"), "seq": data.get("seq"), **msg})
        elif mtype == "ticker":
            self.out.jsonl("ticker", {"recv_ts_ms": recv_ms, "sid": data.get("sid"), **msg})
        elif mtype == "subscribed":
            ticker = self.cmd_ticker.get(data.get("id"))
            if ticker in self.subs:
                self.subs[ticker]["sids"].add(msg.get("sid"))
                self.sid_tickers[msg.get("sid")] = {ticker}
        elif mtype == "ok" and "market_tickers" in msg:
            # Reply to a subscribe merged into an existing sid (or to delete_markets):
            # msg.market_tickers is the sid's full market list after the change.
            sid = data.get("sid")
            if data.get("seq") is not None and sid in self.last_seq:
                self.last_seq[sid] = data["seq"]  # the ack uses up a seq number on the sid
            self.sid_tickers[sid] = set(msg["market_tickers"])
            for t in msg["market_tickers"]:
                if t in self.subs:
                    self.subs[t]["sids"].add(sid)
            self.out.jsonl("other", {"recv_ts_ms": recv_ms, **data})
        elif mtype == "error":
            print(f"[error] {data}")
            self.out.jsonl("other", {"recv_ts_ms": recv_ms, **data})
        else:
            # Unknown / unexpected message types are kept verbatim.
            self.out.jsonl("other", {"recv_ts_ms": recv_ms, **data})

    async def read(self):
        async for raw in self.ws:
            recv_ms = int(time.time() * 1000)
            self.handle(json.loads(raw), recv_ms)


async def run(key_id, key, writer):
    while True:
        try:
            headers = auth_headers(key_id, key, "GET", WS_PATH)
            async with websockets.connect(WS_URL, additional_headers=headers, ping_interval=10, max_size=None) as ws:
                print("[connected]")
                session = Session(ws, writer)
                await session.subscribe_brti()
                tasks = [asyncio.create_task(t) for t in (session.read(), session.schedule(), session.report())]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
                for t in pending:
                    t.cancel()
                for t in done:
                    t.result()  # re-raise whatever ended the session
        except SeqGap as e:
            # A missed order-book message means our book would be wrong:
            # reconnect so Kalshi sends fresh snapshots.
            print(f"[gap] {e} - reconnecting for a fresh snapshot")
        except websockets.InvalidStatus as e:
            if e.response.status_code in (401, 403):
                sys.exit(f"WebSocket auth rejected ({e.response.status_code}); check the keys in .env")
            print(f"[warn] {e}; retrying in 5s")
            await asyncio.sleep(5)
        except (websockets.ConnectionClosed, OSError) as e:
            print(f"[warn] connection lost: {e!r}; reconnecting in 2s")
            await asyncio.sleep(2)
        finally:
            writer.flush()


def settled_markets(since_ts):
    params = {"series_ticker": SERIES, "status": "settled", "min_close_ts": int(since_ts), "limit": 100}
    resp = requests.get(HOST + REST_PREFIX + "/markets", params=params, timeout=15)
    resp.raise_for_status()
    return resp.json()["markets"]


async def log_settlements(writer, base):
    """Append each market to markets.csv once Kalshi has settled it."""
    seen = set()
    for path in Path(base).glob("*/markets.csv"):
        with open(path, newline="", encoding="utf-8") as f:
            seen.update(row["ticker"] for row in csv.DictReader(f))
    while True:
        try:
            markets = await asyncio.to_thread(settled_markets, time.time() - 3600)
        except requests.RequestException as e:
            print(f"[warn] settlement lookup failed: {e}")
            markets = []
        for m in sorted(markets, key=lambda m: m["close_time"]):
            if m["ticker"] in seen:
                continue
            seen.add(m["ticker"])
            writer.row("markets", {k: m.get(k) for k in CSV_FIELDS["markets"] if k in m} | {
                "volume": m.get("volume_fp", m.get("volume")),
                "open_interest": m.get("open_interest_fp", m.get("open_interest"))})
            print(f"[settled] {m['ticker']} strike={m.get('floor_strike')} final={m.get('expiration_value')} -> {m.get('result')}")
        writer.flush()
        await asyncio.sleep(SETTLE_POLL_S)


async def record(key_id, key, writer, base):
    await asyncio.gather(run(key_id, key, writer), log_settlements(writer, base))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="verify API credentials and exit")
    ap.add_argument("--out", default=str(ROOT / "data" / "live"), help="output directory")
    args = ap.parse_args()

    key_id, key = load_credentials()
    check_credentials(key_id, key)
    if args.check:
        return

    writer = Writer(args.out)
    print(f"Recording {SERIES} to {args.out} (Ctrl+C to stop)")
    try:
        asyncio.run(record(key_id, key, writer, args.out))
    except KeyboardInterrupt:
        pass
    finally:
        writer.close()
        print("Stopped.")


if __name__ == "__main__":
    main()
