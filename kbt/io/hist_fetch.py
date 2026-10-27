"""Long history for statistical power.

    python -m kbt.io.hist_fetch --probe      # CF Benchmarks passthrough access, schema, granularity, lookback
    python -m kbt.io.hist_fetch --markets    # all settled KXBTC15M markets (live + historical tier)
    python -m kbt.io.hist_fetch --candles    # 1-min candles per market, resumable
    python -m kbt.io.hist_fetch --brti       # historical BRTI hour by hour, resumable
    python -m kbt.io.hist_fetch --settle-check

Credentials are loaded only through load_credentials(); nothing secret is printed.
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

from kbt.config import load_config

CF_PATH = "/trade-api/v2/cfbenchmarks/history/values"
CF_HOSTS = ["https://external-api.kalshi.com", "https://api.elections.kalshi.com"]


def iso_hour(dt):
    return dt.strftime("%Y-%m-%dT%H:00:00.000Z")


class Pacer:
    """At most `rate` calls per second."""

    def __init__(self, rate):
        self.dt = 1.0 / rate
        self.next = 0.0

    def wait(self):
        now = time.monotonic()
        if now < self.next:
            time.sleep(self.next - now)
        self.next = max(now, self.next) + self.dt


class CF:
    """Signed GETs against Kalshi's CF Benchmarks passthrough."""

    def __init__(self, host, rate=3.5):
        from kbt.auth import auth_headers, load_credentials

        self.host = host
        self.key_id, self.key = load_credentials()
        self._headers = auth_headers
        self.pacer = Pacer(rate)
        self.s = requests.Session()

    def history(self, hour_dt, index="BRTI", timespan="HOUR", retries=5):
        params = {"id": index, "timespan": timespan, "timestamp": iso_hour(hour_dt)}
        for attempt in range(retries):
            self.pacer.wait()
            h = self._headers(self.key_id, self.key, "GET", CF_PATH)
            try:
                r = self.s.get(self.host + CF_PATH, params=params, headers=h, timeout=30)
            except requests.RequestException:
                if attempt == retries - 1:
                    raise
                time.sleep(2 ** attempt)
                continue
            if r.status_code in (429, 503) and attempt < retries - 1:
                time.sleep(2 ** attempt)
                continue
            return r
        return r


def _summarize_payload(js):
    data = js.get("data", js) if isinstance(js, dict) else js
    payload = data.get("payload", data) if isinstance(data, dict) else data
    info = {"top_keys": list(js.keys()) if isinstance(js, dict) else type(js).__name__}
    if isinstance(data, dict):
        info["data_keys"] = list(data.keys())
    if isinstance(payload, list):
        info["n_points"] = len(payload)
        info["first"] = payload[:3]
        info["last"] = payload[-2:]
    else:
        info["payload_type"] = type(payload).__name__
        info["payload_preview"] = json.dumps(payload)[:600]
    return info, payload


def probe(cfg):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    out = {}
    for host in CF_HOSTS:
        cf = CF(host)
        r = cf.history(now - timedelta(hours=3))
        res = {"status": r.status_code}
        try:
            js = r.json()
        except ValueError:
            res["body"] = r.text[:300]
            out[host] = res
            print(host, res)
            continue
        if r.status_code != 200:
            res["body"] = json.dumps(js)[:400]
            out[host] = res
            print(host, res)
            continue
        info, payload = _summarize_payload(js)
        res.update(info)
        if isinstance(payload, list) and payload:
            ts = [_point_ts(p) for p in payload]
            ts = [t for t in ts if t is not None]
            if len(ts) > 1:
                import numpy as np
                d = np.diff(sorted(ts))
                res["dt_ms_median"] = float(np.median(d))
                res["dt_ms_min"] = float(d.min())
                res["dt_ms_max"] = float(d.max())
                res["span_ms"] = int(max(ts) - min(ts))
        # lookback
        look = {}
        for days in (1, 7, 30, 90, 180, 365, 730):
            r2 = cf.history(now - timedelta(days=days))
            n = None
            if r2.status_code == 200:
                _, p2 = _summarize_payload(r2.json())
                n = len(p2) if isinstance(p2, list) else None
            look[days] = (r2.status_code, n)
        res["lookback_days"] = look
        out[host] = res
        print(host, json.dumps(res, indent=1, default=str))
    # Kalshi historical tier
    base = cfg.market.rest_base
    try:
        cut = requests.get(base + "/historical/cutoff", timeout=15)
        out["historical_cutoff"] = {"status": cut.status_code, "body": cut.json() if cut.ok else cut.text[:300]}
    except requests.RequestException as e:
        out["historical_cutoff"] = {"error": repr(e)}
    print("historical_cutoff", out["historical_cutoff"])
    path = cfg.paths.hist_dir / "cf_probe.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print("wrote", path)
    return out


def _point_ts(p):
    """Timestamp (ms) of one CF history point, whatever its shape."""
    if isinstance(p, dict):
        for k in ("time", "timestamp", "t", "ts"):
            if k in p:
                v = p[k]
                if isinstance(v, (int, float)):
                    return int(v if v > 1e11 else v * 1000)
                try:
                    return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)
                except ValueError:
                    return None
    if isinstance(p, (list, tuple)) and p:
        v = p[0]
        if isinstance(v, (int, float)):
            return int(v if v > 1e11 else v * 1000)
    return None


# ---------------------------------------------------------------- Kalshi markets + candles (public)

class Rest:
    def __init__(self, base, rate):
        self.base = base
        self.pacer = Pacer(rate)
        self.s = requests.Session()

    def get(self, path, params=None, retries=6):
        for attempt in range(retries):
            self.pacer.wait()
            try:
                r = self.s.get(self.base + path, params=params, timeout=30)
            except requests.RequestException:
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"GET {path} failed after {retries} tries")


def _ms(s):
    if not s:
        return None
    return int(pd.Timestamp(s).value // 1_000_000)  # 3.10 fromisoformat rejects 5-digit fractions


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return np.nan


def market_row(m, tier):
    return {
        "ticker": m["ticker"], "open_ms": _ms(m.get("open_time")), "close_ms": _ms(m.get("close_time")),
        "floor_strike": _f(m.get("floor_strike")), "expiration_value": _f(m.get("expiration_value")),
        "result": m.get("result") or None, "status": m.get("status"),
        "volume": _f(m.get("volume_fp")), "open_interest": _f(m.get("open_interest_fp")),
        "settlement_ms": _ms(m.get("settlement_ts")), "tier": tier,
    }


def fetch_markets(cfg, log=print):
    """Every settled market of the series from the live and historical tiers -> hist/markets.parquet."""
    rest = Rest(cfg.market.rest_base, cfg.hist.rest_rate)
    rows = []
    for tier, path, extra in (("live", "/markets", {"status": "settled"}), ("historical", "/historical/markets", {})):
        cursor, n = None, 0
        while True:
            params = {"series_ticker": cfg.market.series, "limit": 1000, **extra}
            if cursor:
                params["cursor"] = cursor
            js = rest.get(path, params)
            ms = js.get("markets", [])
            rows += [market_row(m, tier) for m in ms if m["ticker"].startswith(cfg.market.series + "-")]
            n += len(ms)
            cursor = js.get("cursor")
            if not cursor or not ms:
                break
        log(f"[markets] {tier}: {n}")
    df = pd.DataFrame(rows).drop_duplicates("ticker", keep="first").sort_values("close_ms").reset_index(drop=True)
    for c in ("open_ms", "close_ms", "settlement_ms"):
        df[c] = df[c].astype("Int64")
    out = cfg.paths.hist_dir / "markets.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out, index=False)
    log(f"[markets] {len(df)} settled markets {pd.to_datetime(df.close_ms.min(), unit='ms')} -> "
        f"{pd.to_datetime(df.close_ms.max(), unit='ms')} -> {out}")
    return df


def candle_rows(ticker, js):
    rows = []
    for c in js.get("candlesticks", []):
        row = {"ticker": ticker, "end_ts": int(c["end_period_ts"]),
               "volume": _f(c.get("volume_fp", c.get("volume"))),
               "open_interest": _f(c.get("open_interest_fp", c.get("open_interest")))}
        for g in ("price", "yes_bid", "yes_ask"):
            for k, v in (c.get(g) or {}).items():
                k = k.replace("_dollars", "")
                row[f"{g}_{k}"] = _f(v)
        rows.append(row)
    return rows


def fetch_candles(cfg, log=print, max_markets=None):
    """1-min candles for every market in hist/markets.parquet, resumable via part files."""
    mk = pd.read_parquet(cfg.paths.hist_dir / "markets.parquet")
    cdir = cfg.paths.hist_dir / "candles"
    cdir.mkdir(parents=True, exist_ok=True)
    done = set()
    for f in cdir.glob("part-*.parquet"):
        done |= set(pd.read_parquet(f, columns=["ticker"])["ticker"].astype(str))
    empty_path = cdir / "empty.json"
    empty = set(json.loads(empty_path.read_text())) if empty_path.exists() else set()
    todo = mk[~mk["ticker"].isin(done | empty)].sort_values("close_ms", ascending=False)
    if max_markets:
        todo = todo.head(max_markets)
    log(f"[candles] {len(done)} done, {len(empty)} empty, {len(todo)} to fetch")
    rest = Rest(cfg.market.rest_base, cfg.hist.rest_rate)
    buf, part = [], len(list(cdir.glob("part-*.parquet")))
    t0 = time.time()

    def flush():
        nonlocal buf, part
        if buf:
            pd.DataFrame(buf).to_parquet(cdir / f"part-{part:05d}.parquet", index=False)
            part += 1
            buf = []
        empty_path.write_text(json.dumps(sorted(empty)))

    for i, m in enumerate(todo.itertuples(index=False), 1):
        path = (f"/historical/markets/{m.ticker}/candlesticks" if m.tier == "historical"
                else f"/series/{cfg.market.series}/markets/{m.ticker}/candlesticks")
        js = rest.get(path, {"start_ts": int(m.open_ms) // 1000, "end_ts": int(m.close_ms) // 1000,
                             "period_interval": 1})
        rows = candle_rows(m.ticker, js)
        if rows:
            buf += rows
        else:
            empty.add(m.ticker)
        if i % cfg.hist.candle_part_markets == 0:
            flush()
            log(f"[candles] {i}/{len(todo)} ({(time.time() - t0) / i:.2f} s/market)")
    flush()
    log(f"[candles] finished {len(todo)} markets")


def load_candles(cfg=None):
    cfg = cfg or load_config()
    parts = sorted((cfg.paths.hist_dir / "candles").glob("part-*.parquet"))
    if not parts:
        return pd.DataFrame()
    return pd.concat([pd.read_parquet(p) for p in parts], ignore_index=True).drop_duplicates(["ticker", "end_ts"])


# ---------------------------------------------------------------- historical BRTI

def parse_cf_points(js):
    """CF history payload -> DataFrame[ts_ms int64, value float64]."""
    payload = js.get("data", {}).get("payload", [])
    if not payload:
        return pd.DataFrame({"ts_ms": np.zeros(0, "int64"), "value": np.zeros(0)})
    df = pd.DataFrame(payload)
    return pd.DataFrame({"ts_ms": df["time"].astype("int64"), "value": df["value"].astype("float64")})


def fetch_brti(cfg, start=None, end=None, log=print):
    """Backfill data/hist/brti/<date>.parquet hour by hour (all CF ticks: 200 ms where
    available, 1 s further back). A day file is written only when all 24 hours came back,
    so a rerun resumes at the first missing day."""
    bdir = cfg.paths.hist_dir / "brti"
    bdir.mkdir(parents=True, exist_ok=True)
    if start is None:
        start = cfg.hist.brti_start
    if start is None:
        mk = pd.read_parquet(cfg.paths.hist_dir / "markets.parquet")
        start = pd.to_datetime(mk["open_ms"].min(), unit="ms").strftime("%Y-%m-%d")
    end = end or (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    days = pd.date_range(start, end, freq="D", tz="UTC")
    todo = [d for d in days if not (bdir / f"{d:%Y-%m-%d}.parquet").exists()]
    log(f"[brti] {len(days) - len(todo)} days present, {len(todo)} to fetch ({start} -> {end})")
    cf = CF(CF_HOSTS[0], cfg.hist.cf_rate)
    bad = {}
    for k, day in enumerate(sorted(todo, reverse=True), 1):  # newest first: most useful
        frames, ok = [], True
        for h in range(24):
            r = cf.history(day.to_pydatetime() + timedelta(hours=h))
            if r.status_code != 200:
                ok = False
                bad[f"{day:%Y-%m-%d}"] = r.status_code
                if r.status_code in (401, 403):
                    raise SystemExit(f"CF passthrough refused ({r.status_code}): no entitlement")
                break
            frames.append(parse_cf_points(r.json()))
        if not ok:
            continue
        df = pd.concat(frames, ignore_index=True).drop_duplicates("ts_ms").sort_values("ts_ms")
        lo = int(day.timestamp() * 1000)
        df = df[(df.ts_ms >= lo) & (df.ts_ms < lo + 86_400_000)].reset_index(drop=True)
        df.to_parquet(bdir / f"{day:%Y-%m-%d}.parquet", index=False)
        if k % 10 == 0 or k == len(todo):
            log(f"[brti] {k}/{len(todo)} {day:%Y-%m-%d}: {len(df)} ticks")
    if bad:
        log(f"[brti] failed days (rerun to retry): {bad}")


def load_hist_brti(start_ms, end_ms, cfg=None):
    """Historical CF ticks with start_ms <= ts_ms <= end_ms."""
    cfg = cfg or load_config()
    bdir = cfg.paths.hist_dir / "brti"
    days = pd.date_range(pd.to_datetime(start_ms, unit="ms").normalize(), pd.to_datetime(end_ms, unit="ms"), freq="D")
    frames = [pd.read_parquet(bdir / f"{d:%Y-%m-%d}.parquet") for d in days
              if (bdir / f"{d:%Y-%m-%d}.parquet").exists()]
    if not frames:
        return pd.DataFrame({"ts_ms": np.zeros(0, "int64"), "value": np.zeros(0)})
    df = pd.concat(frames, ignore_index=True)
    return df[(df.ts_ms >= start_ms) & (df.ts_ms <= end_ms)].reset_index(drop=True)


# ---------------------------------------------------------------- settlement check

def settle_values(ticks: pd.DataFrame, close_ms: np.ndarray, window_s=60, end_offset_s=-1):
    """Mean of the `window_s` one-second ticks ending at T + end_offset_s (default T-60 .. T-1,
    the official rule, see config.yaml) and how many of them were found."""
    one = ticks[ticks["ts_ms"] % 1000 == 0].drop_duplicates("ts_ms").set_index("ts_ms")["value"]
    offs = (np.arange(-(window_s - 1), 1) + end_offset_s) * 1000
    grid = np.asarray(close_ms, dtype="int64")[:, None] + offs[None, :]
    vals = one.reindex(grid.ravel()).to_numpy().reshape(grid.shape)
    n = np.isfinite(vals).sum(axis=1)
    with np.errstate(invalid="ignore"), warnings_off():
        mean = np.nanmean(vals, axis=1)
    return mean, n


class warnings_off:
    def __enter__(self):
        import warnings
        self._w = warnings.catch_warnings()
        self._w.__enter__()
        warnings.simplefilter("ignore", RuntimeWarning)

    def __exit__(self, *a):
        return self._w.__exit__(*a)


def round_half_up_cents(x):
    """Kalshi rounds the settlement average half up to the cent (numpy rounds half to even)."""
    return np.floor(np.asarray(x, dtype="float64") * 100 + 0.5 + 1e-7) / 100


def settle_check(cfg, log=print):
    """Recompute each market's settlement from historical CF ticks and compare with expiration_value."""
    mk = pd.read_parquet(cfg.paths.hist_dir / "markets.parquet")
    mk = mk[mk["expiration_value"].notna()].copy()
    have = {p.stem for p in (cfg.paths.hist_dir / "brti").glob("*.parquet")}
    mk["day"] = pd.to_datetime(mk["close_ms"].astype("int64"), unit="ms").dt.strftime("%Y-%m-%d")
    mk = mk[mk["day"].isin(have)]
    out = []
    for day, g in mk.groupby("day"):
        ticks = load_hist_brti(int(g.close_ms.min()) - 61_000, int(g.close_ms.max()), cfg)
        mean, n = settle_values(ticks, g["close_ms"].to_numpy(dtype="int64"), cfg.market.window_s,
                                cfg.market.settle_end_offset_s)
        out.append(g.assign(cf_mean=mean, cf_n=n))
    if not out:
        log("[settle] no overlap between markets and downloaded BRTI")
        return pd.DataFrame()
    res = pd.concat(out, ignore_index=True)
    res["diff"] = res["cf_mean"] - res["expiration_value"]
    res["settle_official"] = round_half_up_cents(res["cf_mean"])
    res["diff_round"] = res["settle_official"] - res["expiration_value"]
    # NA where the market has no floor_strike (nothing to compare against)
    ok = (res["cf_mean"] >= res["floor_strike"]) == (res["result"] == "yes")
    res["result_ok"] = ok.astype("boolean").mask(res["floor_strike"].isna())
    res.to_parquet(cfg.paths.hist_dir / "settle_check.parquet", index=False)
    full = res[res.cf_n == cfg.market.window_s]
    log(f"[settle] {len(res)} markets, {len(full)} with all {cfg.market.window_s} ticks; "
        f"exact to the cent: {(full.diff_round.abs() < 0.005).mean():.4f}; "
        f"within 1 cent: {(full.diff_round.abs() < 0.015).mean():.4f}; "
        f"result == (mean >= strike): {full.result_ok.mean():.4f}")
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--markets", action="store_true")
    ap.add_argument("--candles", action="store_true")
    ap.add_argument("--max-markets", type=int, default=None, help="limit the candle fetch (testing)")
    ap.add_argument("--brti", action="store_true")
    ap.add_argument("--start", help="BRTI backfill first day (default: hist.brti_start or first market)")
    ap.add_argument("--end", help="BRTI backfill last day (default: yesterday UTC)")
    ap.add_argument("--settle-check", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config()
    if args.probe:
        probe(cfg)
    if args.markets:
        fetch_markets(cfg)
    if args.candles:
        fetch_candles(cfg, max_markets=args.max_markets)
    if args.brti:
        fetch_brti(cfg, args.start, args.end)
    if args.settle_check:
        settle_check(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
