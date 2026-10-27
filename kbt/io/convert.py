"""Convert a raw recorder day folder (data/live/<date>/) into typed parquet.

    python -m kbt.io.convert --date 2026-10-21
    python -m kbt.io.convert --all            # every complete day not yet converted
    python -m kbt.io.convert --all --force    # reconvert everything

Writes data/parquet/<date>/:
  brti_5hz.parquet     ts_ms (= CF source_ts_ms), value, received_at, recv_ts_ms, seq
  brti_1hz.parquet     same + avg_60s, avg_60s_n, settle_avg, settle_n, settle_window_end_ms
  book_deltas.parquet  orderbook.csv.gz typed: int64 times, float price/qty, dictionary ticker/kind/side
  ticker.parquet       ticker channel, numeric strings parsed
  trades.parquet       trade channel, numeric strings parsed
  markets.parquet      settled markets with open_ms / close_ms / settlement_ms
  control.parquet      other.jsonl (subscription acks, unsubscribes, errors)
  _manifest.json       source sizes/mtimes, row counts, converter version

A day is skipped when its manifest matches the current sources and converter
version (idempotent). The current UTC day is never converted unless
--include-today is given, because the recorder is still appending to it.
"""
import argparse
import gzip
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from kbt.config import load_config

VERSION = 1
SOURCES = ["orderbook.csv.gz", "brti.csv.gz", "ticker.jsonl.gz", "trades.jsonl.gz", "markets.csv", "other.jsonl.gz"]

BOOK_SCHEMA = pa.schema([
    ("recv_ts_ms", pa.int64()),
    ("ts_ms", pa.int64()),
    ("sending_ts_ms", pa.int64()),
    ("ticker", pa.dictionary(pa.int32(), pa.string())),
    ("kind", pa.dictionary(pa.int32(), pa.string())),
    ("side", pa.dictionary(pa.int32(), pa.string())),
    ("price", pa.float64()),
    ("qty", pa.float64()),
    ("sid", pa.int32()),
    ("seq", pa.int64()),
])

TICKER_SCHEMA = pa.schema([
    ("recv_ts_ms", pa.int64()),
    ("ts_ms", pa.int64()),
    ("sid", pa.int32()),
    ("ticker", pa.dictionary(pa.int32(), pa.string())),
    ("price", pa.float64()),
    ("yes_bid", pa.float64()),
    ("yes_ask", pa.float64()),
    ("yes_bid_size", pa.float64()),
    ("yes_ask_size", pa.float64()),
    ("volume", pa.float64()),
    ("open_interest", pa.float64()),
    ("last_trade_size", pa.float64()),
])
TICKER_COLS = {  # raw json key -> output column
    "recv_ts_ms": "recv_ts_ms", "ts_ms": "ts_ms", "sid": "sid", "market_ticker": "ticker",
    "price_dollars": "price", "yes_bid_dollars": "yes_bid", "yes_ask_dollars": "yes_ask",
    "yes_bid_size_fp": "yes_bid_size", "yes_ask_size_fp": "yes_ask_size", "volume_fp": "volume",
    "open_interest_fp": "open_interest", "last_trade_size_fp": "last_trade_size",
}

TRADES_SCHEMA = pa.schema([
    ("recv_ts_ms", pa.int64()),
    ("ts_ms", pa.int64()),
    ("sid", pa.int32()),
    ("seq", pa.int64()),
    ("ticker", pa.dictionary(pa.int32(), pa.string())),
    ("trade_id", pa.string()),
    ("yes_price", pa.float64()),
    ("no_price", pa.float64()),
    ("count", pa.float64()),
    ("taker_side", pa.dictionary(pa.int32(), pa.string())),
    ("taker_book_side", pa.dictionary(pa.int32(), pa.string())),
    ("is_block_trade", pa.bool_()),
])
TRADES_COLS = {
    "recv_ts_ms": "recv_ts_ms", "ts_ms": "ts_ms", "sid": "sid", "seq": "seq", "market_ticker": "ticker",
    "trade_id": "trade_id", "yes_price_dollars": "yes_price", "no_price_dollars": "no_price",
    "count_fp": "count", "taker_side": "taker_side", "taker_book_side": "taker_book_side",
    "is_block_trade": "is_block_trade",
}


def utc_today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def iso_to_ms(s):
    t = pd.to_datetime(s, utc=True, format="ISO8601")
    return (t - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(milliseconds=1)


def _source_stamp(raw):
    return {name: {"size": (raw / name).stat().st_size, "mtime": (raw / name).stat().st_mtime}
            for name in SOURCES if (raw / name).exists()}


def is_current(raw, out):
    """True if out/ holds a conversion of exactly these sources by this converter version."""
    man = out / "_manifest.json"
    if not man.exists():
        return False
    try:
        m = json.loads(man.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return m.get("version") == VERSION and m.get("sources") == _source_stamp(raw)


def _int64(s, fallback=None):
    v = pd.to_numeric(s, errors="coerce")
    if fallback is not None:
        v = v.fillna(fallback)
    return v.astype("int64")


def _table(df, schema):
    cols = []
    for f in schema:
        v = df[f.name]
        if pa.types.is_dictionary(f.type):
            cols.append(pa.array(v.astype("string").to_numpy(dtype=object, na_value=None)).dictionary_encode())
        else:
            cols.append(pa.array(v, type=f.type, from_pandas=True))
    return pa.Table.from_arrays(cols, schema=schema)


# ---------------------------------------------------------------- per-file converters

def convert_book(src, dst, chunk_rows):
    dtype = {"ticker": "string", "kind": "string", "side": "string", "price": "float64", "qty": "float64"}
    n = 0
    with pq.ParquetWriter(dst, BOOK_SCHEMA, compression="zstd") as w:
        for df in pd.read_csv(src, dtype=dtype, chunksize=chunk_rows):
            df["sending_ts_ms"] = _int64(df["sending_ts_ms"])
            df["recv_ts_ms"] = _int64(df["recv_ts_ms"])
            df["ts_ms"] = _int64(df["ts_ms"], fallback=df["sending_ts_ms"])
            df["sid"] = _int64(df["sid"]).astype("int32")
            df["seq"] = _int64(df["seq"])
            w.write_table(_table(df, BOOK_SCHEMA))
            n += len(df)
    return n


def convert_brti(src, out):
    df = pd.read_csv(src, dtype={"channel": "string"})
    df["ts_ms"] = df["source_ts_ms"].astype("int64")
    common = ["ts_ms", "value", "received_at", "recv_ts_ms", "seq"]
    fast = df[df["channel"] == "5hz"][common].reset_index(drop=True)
    slow = df[df["channel"] == "1hz"][common + ["avg_60s", "avg_60s_n", "settle_avg", "settle_n",
                                               "settle_window_end_ms"]].reset_index(drop=True)
    for d in (fast, slow):
        for c in ("received_at", "recv_ts_ms", "seq"):
            d[c] = d[c].astype("int64")
    for c in ("avg_60s_n", "settle_n", "settle_window_end_ms"):
        slow[c] = slow[c].astype("Int64")
    fast.to_parquet(out / "brti_5hz.parquet", index=False, compression="zstd")
    slow.to_parquet(out / "brti_1hz.parquet", index=False, compression="zstd")
    return {"brti_5hz": len(fast), "brti_1hz": len(slow)}


def convert_jsonl(src, dst, cols, schema, chunk_rows):
    """Chunked jsonl -> parquet keeping `cols`; strings ending in _dollars/_fp become floats."""
    n, unknown = 0, set()
    with pq.ParquetWriter(dst, schema, compression="zstd") as w:
        for df in pd.read_json(src, lines=True, chunksize=chunk_rows, dtype=False, compression="gzip"):
            unknown |= set(df.columns) - set(cols)
            df = df.reindex(columns=list(cols)).rename(columns=cols)
            for f in schema:
                if f.type == pa.float64():
                    df[f.name] = pd.to_numeric(df[f.name], errors="coerce")
                elif f.type in (pa.int64(), pa.int32()):
                    df[f.name] = pd.to_numeric(df[f.name], errors="coerce").astype("Int64")
                elif f.type == pa.bool_():
                    df[f.name] = df[f.name].map(lambda v: v is True)
            w.write_table(_table(df, schema))
            n += len(df)
    return n, sorted(unknown)


def convert_markets(src, dst):
    df = pd.read_csv(src, dtype={"ticker": "string", "result": "string"})
    df["open_ms"] = iso_to_ms(df["open_time"])
    df["close_ms"] = iso_to_ms(df["close_time"])
    df["settlement_ms"] = iso_to_ms(df["settlement_ts"]).astype("Int64")
    for c in ("floor_strike", "expiration_value", "volume", "open_interest"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.drop_duplicates("ticker").sort_values("close_ms").reset_index(drop=True)
    df.to_parquet(dst, index=False, compression="zstd")
    return len(df)


def convert_control(src, dst):
    rows = []
    with gzip.open(src, "rt", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            d = json.loads(line)
            msg = d.get("msg") if isinstance(d.get("msg"), dict) else {}
            rows.append({
                "recv_ts_ms": d.get("recv_ts_ms"),
                "sending_ts_ms": d.get("sending_ts_ms"),
                "type": d.get("type"),
                "id": d.get("id"),
                "sid": d.get("sid"),
                "seq": d.get("seq"),
                "market_tickers": ",".join(msg.get("market_tickers") or []),
                "raw": line.strip(),
            })
    df = pd.DataFrame(rows, columns=["recv_ts_ms", "sending_ts_ms", "type", "id", "sid", "seq", "market_tickers", "raw"])
    for c in ("recv_ts_ms", "sending_ts_ms", "id", "sid", "seq"):
        df[c] = df[c].astype("Int64")
    df.to_parquet(dst, index=False, compression="zstd")
    return len(df)


# ---------------------------------------------------------------- day driver

def convert_day(day, cfg=None, force=False, include_today=False, log=print):
    """Convert one day. Returns the manifest dict, or None if skipped."""
    cfg = cfg or load_config()
    raw = cfg.paths.raw_dir / day
    out = cfg.paths.parquet_dir / day
    if not raw.is_dir():
        raise FileNotFoundError(raw)
    if day == utc_today() and not include_today:
        log(f"[skip] {day}: current UTC day, recorder still appending (use --include-today)")
        return None
    if not force and is_current(raw, out):
        log(f"[skip] {day}: up to date")
        return None

    t0 = time.time()
    stamp = _source_stamp(raw)
    tmp = out.with_name(out.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    rows, warnings = {}, {}
    chunk = cfg.data.csv_chunk_rows
    if (raw / "brti.csv.gz").exists():
        rows.update(convert_brti(raw / "brti.csv.gz", tmp))
    if (raw / "orderbook.csv.gz").exists():
        rows["book_deltas"] = convert_book(raw / "orderbook.csv.gz", tmp / "book_deltas.parquet", chunk)
    if (raw / "ticker.jsonl.gz").exists():
        rows["ticker"], warnings["ticker_unknown_cols"] = convert_jsonl(
            raw / "ticker.jsonl.gz", tmp / "ticker.parquet", TICKER_COLS, TICKER_SCHEMA, chunk)
    if (raw / "trades.jsonl.gz").exists():
        rows["trades"], warnings["trades_unknown_cols"] = convert_jsonl(
            raw / "trades.jsonl.gz", tmp / "trades.parquet", TRADES_COLS, TRADES_SCHEMA, chunk)
    if (raw / "markets.csv").exists():
        rows["markets"] = convert_markets(raw / "markets.csv", tmp / "markets.parquet")
    if (raw / "other.jsonl.gz").exists():
        rows["control"] = convert_control(raw / "other.jsonl.gz", tmp / "control.parquet")

    manifest = {"day": day, "version": VERSION, "sources": stamp, "rows": rows, "warnings": warnings,
                "converted_at": datetime.now(timezone.utc).isoformat(), "seconds": round(time.time() - t0, 1)}
    (tmp / "_manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    if out.exists():
        shutil.rmtree(out)
    tmp.rename(out)
    log(f"[done] {day}: {rows} in {manifest['seconds']} s")
    return manifest


def raw_days(cfg=None):
    cfg = cfg or load_config()
    return sorted(p.name for p in cfg.paths.raw_dir.iterdir() if p.is_dir() and len(p.name) == 10)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--date", help="UTC day, YYYY-MM-DD")
    g.add_argument("--all", action="store_true", help="every day folder under raw_dir")
    ap.add_argument("--force", action="store_true", help="reconvert even if up to date")
    ap.add_argument("--include-today", action="store_true", help="also convert the current UTC day (partial)")
    args = ap.parse_args(argv)
    cfg = load_config()
    days = raw_days(cfg) if args.all else [args.date]
    for day in days:
        convert_day(day, cfg, force=args.force, include_today=args.include_today)
    return 0


if __name__ == "__main__":
    sys.exit(main())
