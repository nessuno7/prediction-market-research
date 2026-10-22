"""Fetch Kalshi 15-minute Bitcoin ("BTC price up in next 15 mins?") market data.

Series: KXBTC15M. Each market opens on a 15-min boundary and settles YES if the
60s-average BRTI at close >= the 60s-average BRTI at open (`floor_strike`).

Outputs (CSV, in --out):
  markets.csv  one row per market: times, strike, settlement value, result, volume
  candles.csv  1-minute candlesticks per market (trade price + yes bid/ask OHLC)
  trades.csv   every individual trade (only with --trades; many more requests)

Uses Kalshi's public market-data endpoints, so no API key is needed.

Examples:
  python fetch_btc15m.py                    # last 96 settled markets (~1 day)
  python fetch_btc15m.py --markets 672      # ~1 week
  python fetch_btc15m.py --markets 96 --trades
"""

import argparse
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests

BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"

session = requests.Session()


def get(path, params=None, retries=5):
    """GET with simple backoff on rate limiting / transient errors."""
    for attempt in range(retries):
        resp = session.get(f"{BASE_URL}{path}", params=params, timeout=30)
        if resp.status_code == 429 or resp.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        resp.raise_for_status()
        return resp.json()
    resp.raise_for_status()


def iso_to_ts(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def fetch_markets(n, status="settled"):
    """Most recent `n` markets of the series with the given status."""
    markets, cursor = [], None
    while len(markets) < n:
        params = {"series_ticker": SERIES, "status": status, "limit": min(1000, n - len(markets))}
        if cursor:
            params["cursor"] = cursor
        data = get("/markets", params)
        markets.extend(data["markets"])
        cursor = data.get("cursor")
        if not cursor or not data["markets"]:
            break
    return markets[:n]


def fetch_candles(market, period=1):
    """1-minute (or `period`-minute) candlesticks covering the market's life."""
    params = {
        "start_ts": iso_to_ts(market["open_time"]),
        "end_ts": iso_to_ts(market["close_time"]),
        "period_interval": period,
    }
    data = get(f"/series/{SERIES}/markets/{market['ticker']}/candlesticks", params)
    rows = []
    for c in data.get("candlesticks", []):
        row = {
            "ticker": market["ticker"],
            "end_period_ts": c["end_period_ts"],
            "volume": float(c.get("volume_fp", 0)),
            "open_interest": float(c.get("open_interest_fp", 0)),
        }
        for group in ("price", "yes_bid", "yes_ask"):
            for k, v in (c.get(group) or {}).items():
                row[f"{group}_{k.removesuffix('_dollars')}"] = float(v) if v is not None else None
        rows.append(row)
    return rows


def fetch_trades(ticker):
    trades, cursor = [], None
    while True:
        params = {"ticker": ticker, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        data = get("/markets/trades", params)
        trades.extend(data["trades"])
        cursor = data.get("cursor")
        if not cursor or not data["trades"]:
            return trades


def market_row(m):
    return {
        "ticker": m["ticker"],
        "open_time": m["open_time"],
        "close_time": m["close_time"],
        "status": m["status"],
        "result": m.get("result"),
        "floor_strike": m.get("floor_strike"),  # BTC reference price at open
        "expiration_value": float(m["expiration_value"]) if m.get("expiration_value") else None,
        "volume": float(m.get("volume_fp", 0)),
        "open_interest": float(m.get("open_interest_fp", 0)),
        "last_price": float(m.get("last_price_dollars", 0)),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--markets", type=int, default=96, help="number of most recent settled markets (default 96 = 1 day)")
    ap.add_argument("--period", type=int, default=1, choices=[1, 60, 1440], help="candle interval in minutes")
    ap.add_argument("--trades", action="store_true", help="also download every individual trade")
    ap.add_argument("--out", default="data", help="output directory")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    print(f"Fetching {args.markets} settled {SERIES} markets...")
    markets = fetch_markets(args.markets)
    mdf = pd.DataFrame([market_row(m) for m in markets])
    for col in ("open_time", "close_time"):
        mdf[col] = pd.to_datetime(mdf[col], utc=True)
    mdf = mdf.sort_values("open_time")
    mdf["btc_change"] = mdf["expiration_value"] - mdf["floor_strike"]
    mdf.to_csv(out / "markets.csv", index=False)
    print(f"  {len(mdf)} markets: {mdf['open_time'].min()} -> {mdf['close_time'].max()}")

    candles, trades = [], []
    for i, m in enumerate(markets, 1):
        candles.extend(fetch_candles(m, args.period))
        if args.trades:
            trades.extend(fetch_trades(m["ticker"]))
        if i % 25 == 0 or i == len(markets):
            print(f"  {i}/{len(markets)} markets processed")
        time.sleep(0.05)  # stay well under the public rate limit

    cdf = pd.DataFrame(candles)
    if not cdf.empty:
        cdf["time"] = pd.to_datetime(cdf["end_period_ts"], unit="s", utc=True)
        cdf = cdf.merge(mdf[["ticker", "open_time"]], on="ticker")
        cdf["minute_in_market"] = (cdf["time"] - cdf["open_time"]).dt.total_seconds() / 60
        cdf = cdf.drop(columns="open_time").sort_values(["time", "ticker"])
    cdf.to_csv(out / "candles.csv", index=False)
    print(f"Wrote {len(cdf)} candles -> {out / 'candles.csv'}")

    if args.trades:
        tdf = pd.DataFrame(trades)
        for col in ("yes_price_dollars", "no_price_dollars", "count_fp"):
            if col in tdf:
                tdf[col] = tdf[col].astype(float)
        if not tdf.empty:
            tdf["created_time"] = pd.to_datetime(tdf["created_time"], utc=True, format="ISO8601")
            tdf = tdf.sort_values("created_time")
        tdf.to_csv(out / "trades.csv", index=False)
        print(f"Wrote {len(tdf)} trades -> {out / 'trades.csv'}")

    print(f"Wrote {len(mdf)} markets -> {out / 'markets.csv'}")


if __name__ == "__main__":
    main()
