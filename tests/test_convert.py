import gzip
import json
import os
import time

import pandas as pd
import pytest

from kbt.config import load_config
from kbt.io import convert
from kbt.io.load import days, load_day, load_range

DAY = "2026-10-21"
T0 = 1792557556000

BOOK_HEADER = "recv_ts_ms,ts_ms,sending_ts_ms,ticker,kind,side,price,qty,sid,seq\n"
BRTI_HEADER = ("recv_ts_ms,source_ts_ms,received_at,channel,value,avg_60s,avg_60s_n,"
               "settle_avg,settle_n,settle_window_end_ms,seq\n")


def write_gz_members(path, chunks):
    """Multi-member gzip, the way record_live.GzipAppender writes it."""
    with open(path, "wb") as f:
        for c in chunks:
            f.write(gzip.compress(c.encode("utf-8")))


def make_raw_day(root, day=DAY):
    raw = root / "data" / "live" / day
    raw.mkdir(parents=True)
    write_gz_members(raw / "orderbook.csv.gz", [
        BOOK_HEADER
        + f"{T0-400},{T0},{T0},TKA,snapshot,yes,0.4000,100.00,3,1\n"
        + f"{T0-400},{T0},{T0},TKA,snapshot,no,0.5500,50.50,3,1\n",
        f"{T0+100},{T0+90},{T0+95},TKA,delta,yes,0.4100,7.25,3,2\n"
        + f"{T0+200},,{T0+200},TKB,snapshot_empty,,,,6,1\n",
    ])
    write_gz_members(raw / "brti.csv.gz", [
        BRTI_HEADER
        + f"{T0-300},{T0},{T0+30},5hz,82726.33,,,,,,1\n"
        + f"{T0-100},{T0+200},{T0+230},5hz,82726.40,,,,,,2\n",
        f"{T0+600},{T0+1000},{T0+1080},1hz,82726.5,82725.8,59,82720.1,3,{T0+60000},1\n"
        + f"{T0+1600},{T0+2000},{T0+2080},1hz,82726.6,82725.9,60,,,,2\n",
    ])
    tick = {"recv_ts_ms": T0, "sid": 5, "market_id": "x", "market_ticker": "TKA", "price_dollars": "0.5400",
            "yes_bid_dollars": "0.4100", "yes_ask_dollars": "0.4500", "volume_fp": "10.00",
            "open_interest_fp": "5.00", "yes_bid_size_fp": "7.25", "yes_ask_size_fp": "50.50",
            "last_trade_size_fp": "1.00", "ts": 1792557556, "ts_ms": T0 + 50, "time": "x"}
    write_gz_members(raw / "ticker.jsonl.gz", [json.dumps(tick) + "\n", json.dumps({**tick, "ts_ms": T0 + 1050}) + "\n"])
    trade = {"recv_ts_ms": T0, "sid": 4, "seq": 1, "trade_id": "a", "market_ticker": "TKA",
             "yes_price_dollars": "0.5400", "no_price_dollars": "0.4600", "count_fp": "89.70", "taker_side": "yes",
             "taker_outcome_side": "yes", "taker_book_side": "bid", "is_block_trade": False, "ts": 1, "ts_ms": T0 + 10}
    write_gz_members(raw / "trades.jsonl.gz", [json.dumps(trade) + "\n"])
    (raw / "markets.csv").write_text(
        "ticker,open_time,close_time,floor_strike,expiration_value,result,volume,open_interest,settlement_ts\n"
        "TKA,2026-10-21T03:30:00Z,2026-10-21T03:45:00Z,82688.59,82663.92,no,3472397.28,798517.74,"
        "2026-10-21T03:45:01.866974Z\n", encoding="utf-8")
    ok = {"recv_ts_ms": T0, "type": "ok", "id": 4, "sid": 3, "seq": 9,
          "msg": {"market_tickers": ["TKA", "TKB"]}, "sending_ts_ms": T0 + 400}
    write_gz_members(raw / "other.jsonl.gz", [json.dumps(ok) + "\n"])
    return raw


@pytest.fixture
def cfg(tmp_path):
    make_raw_day(tmp_path)
    return load_config(root=tmp_path)


def test_convert_types_and_values(cfg):
    man = convert.convert_day(DAY, cfg, log=lambda *_: None)
    assert man["rows"] == {"brti_5hz": 2, "brti_1hz": 2, "book_deltas": 4, "ticker": 2, "trades": 1,
                           "markets": 1, "control": 1}
    book = load_day(DAY, "book_deltas", cfg=cfg)
    assert str(book["ticker"].dtype) == "category"
    assert book["ts_ms"].dtype == "int64"
    assert list(book["kind"]) == ["snapshot", "snapshot", "delta", "snapshot_empty"]
    assert book["qty"].iloc[2] == 7.25
    assert book["ts_ms"].iloc[3] == T0 + 200  # missing ts_ms falls back to sending_ts_ms
    assert pd.isna(book["price"].iloc[3])

    b5 = load_day(DAY, "brti_5hz", cfg=cfg)
    assert list(b5["ts_ms"]) == [T0, T0 + 200]  # ts_ms is the CF source time
    b1 = load_day(DAY, "brti_1hz", cfg=cfg)
    assert b1["settle_n"].iloc[0] == 3 and pd.isna(b1["settle_n"].iloc[1])
    assert b1["settle_avg"].iloc[0] == pytest.approx(82720.1)

    tk = load_day(DAY, "ticker", cfg=cfg)
    assert tk["yes_bid"].iloc[0] == pytest.approx(0.41) and tk["ts_ms"].iloc[1] == T0 + 1050
    tr = load_day(DAY, "trades", cfg=cfg)
    assert tr["count"].iloc[0] == pytest.approx(89.7) and tr["ticker"].iloc[0] == "TKA"

    mk = load_day(DAY, "markets", cfg=cfg)
    assert mk["close_ms"].iloc[0] - mk["open_ms"].iloc[0] == 15 * 60 * 1000
    assert mk["close_ms"].iloc[0] == 1792554300000  # 2026-10-21T03:45:00Z

    ctl = load_day(DAY, "control", cfg=cfg)
    assert ctl["market_tickers"].iloc[0] == "TKA,TKB" and ctl["seq"].iloc[0] == 9
    assert days(cfg) == [DAY]
    assert len(load_range(None, None, "markets", cfg=cfg)) == 1


def test_idempotent_and_detects_source_change(cfg):
    log = []
    assert convert.convert_day(DAY, cfg, log=log.append) is not None
    assert convert.convert_day(DAY, cfg, log=log.append) is None
    assert "up to date" in log[-1]
    src = cfg.paths.raw_dir / DAY / "trades.jsonl.gz"
    with open(src, "ab") as f:
        f.write(gzip.compress(b'{"recv_ts_ms": 1, "ts_ms": 2, "market_ticker": "TKA", "count_fp": "1.00"}\n'))
    os.utime(src, (time.time() + 5, time.time() + 5))
    man = convert.convert_day(DAY, cfg, log=log.append)
    assert man["rows"]["trades"] == 2


def test_skips_current_utc_day(tmp_path, monkeypatch):
    make_raw_day(tmp_path)
    cfg = load_config(root=tmp_path)
    monkeypatch.setattr(convert, "utc_today", lambda: DAY)
    assert convert.convert_day(DAY, cfg, log=lambda *_: None) is None
    assert not (cfg.paths.parquet_dir / DAY).exists()
    assert convert.convert_day(DAY, cfg, include_today=True, log=lambda *_: None) is not None
