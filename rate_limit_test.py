"""Measure how fast Kalshi's public (unauthenticated) REST API can be polled.

Ramps the request rate step by step against the live BTC 15-min market's
endpoints and reports, per step: 429s (rate limited), other errors, latency,
and how many responses came from CloudFront's cache (a cached response is not
fresh data, so polling faster than the cache refreshes gains nothing).

Stops escalating at the first step that gets rate limited.

  python rate_limit_test.py
  python rate_limit_test.py --rates 5 10 20 30 --seconds 20
"""

import argparse
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import requests

BASE = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"

local = threading.local()


def session():
    if not hasattr(local, "s"):
        local.s = requests.Session()
    return local.s


def current_ticker():
    now = int(time.time())
    params = {"series_ticker": SERIES, "status": "open", "min_close_ts": now, "max_close_ts": now + 900}
    markets = requests.get(f"{BASE}/markets", params=params, timeout=15).json()["markets"]
    return markets[0]["ticker"]


def one_request(url):
    t0 = time.perf_counter()
    try:
        r = session().get(url, timeout=10)
        return r.status_code, time.perf_counter() - t0, r.headers.get("X-Cache", ""), r.headers.get("Retry-After")
    except requests.RequestException as e:
        return type(e).__name__, time.perf_counter() - t0, "", None


def run_step(urls, rate, seconds):
    """Fire `rate` requests/second (round-robin over urls) for `seconds`."""
    results = []
    interval = 1 / rate
    n = int(rate * seconds)
    with ThreadPoolExecutor(max_workers=min(64, max(4, rate * 2))) as pool:
        futures = []
        start = time.perf_counter()
        for i in range(n):
            delay = start + i * interval - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            futures.append(pool.submit(one_request, urls[i % len(urls)]))
        results = [f.result() for f in futures]
        elapsed = time.perf_counter() - start
    return results, elapsed


def summarize(rate, results, elapsed):
    codes = Counter(r[0] for r in results)
    lat = sorted(r[1] * 1000 for r in results if r[0] == 200)
    hits = sum(1 for r in results if "Hit" in r[2])
    retry = {r[3] for r in results if r[3]}
    p50 = statistics.median(lat) if lat else float("nan")
    p95 = lat[int(len(lat) * 0.95) - 1] if lat else float("nan")
    print(
        f"{rate:>4}/s target | {len(results) / elapsed:5.1f}/s achieved | "
        f"200={codes.get(200, 0):<5} 429={codes.get(429, 0):<4} other={sum(v for k, v in codes.items() if k not in (200, 429))} | "
        f"latency p50={p50:5.0f}ms p95={p95:5.0f}ms | cache hits={hits}"
        + (f" | Retry-After={retry}" if retry else "")
    )
    others = {k: v for k, v in codes.items() if k not in (200, 429)}
    if others:
        print(f"      other responses: {others}")
    return codes.get(429, 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rates", type=int, nargs="+", default=[2, 5, 10, 15, 20, 30, 40])
    ap.add_argument("--seconds", type=int, default=15, help="duration of each step")
    ap.add_argument("--cooldown", type=int, default=20, help="pause between steps")
    args = ap.parse_args()

    ticker = current_ticker()
    urls = [
        f"{BASE}/markets/{ticker}/orderbook",
        f"{BASE}/markets/trades?ticker={ticker}&limit=100",
        f"{BASE}/markets/{ticker}",
    ]
    print(f"Testing against {ticker} (orderbook / trades / market, round-robin)\n")

    for i, rate in enumerate(args.rates):
        if i:
            time.sleep(args.cooldown)
        results, elapsed = run_step(urls, rate, args.seconds)
        if summarize(rate, results, elapsed):
            print(f"\nRate limited at {rate} req/s. Use something comfortably below the last clean step.")
            break
    else:
        print("\nNo rate limiting at any tested rate.")


if __name__ == "__main__":
    main()
