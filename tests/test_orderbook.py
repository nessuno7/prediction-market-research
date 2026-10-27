import json

import numpy as np
import pandas as pd
import pytest

from kbt.book.orderbook import OrderBook, build_book_day, replay_day, ticker_close_ms
from kbt.config import load_config
from kbt.io.convert import BOOK_SCHEMA, _table

A = "KXBTC15M-26OCT210100-00"  # closes 05:00Z, opens 04:45Z
B = "KXBTC15M-26OCT210115-15"
OPEN_A = ticker_close_ms(A) - 900_000
OPEN_B = ticker_close_ms(B) - 900_000
DAY = "2026-10-21"


# ---------------------------------------------------------------- OrderBook class

def test_ticker_close_ms():
    assert ticker_close_ms(A) == 1792558800000  # 2026-10-21T05:00:00Z
    assert ticker_close_ms("garbage") is None


def test_orderbook_basics():
    ob = OrderBook("X")
    ob.apply_snapshot([("yes", 0.40, 100), ("yes", 0.39, 50), ("no", 0.55, 30), ("no", 0.50, 80)])
    assert ob.valid
    assert ob.best_yes_bid == (0.40, 100)
    assert ob.best_yes_ask == pytest.approx((0.45, 30))
    assert ob.spread == pytest.approx(0.05)
    assert ob.mid == pytest.approx(0.425)
    assert ob.microprice == pytest.approx((0.40 * 30 + 0.45 * 100) / 130)
    ob.apply_delta("no", 0.55, -30)  # level removed
    assert ob.best_yes_ask == pytest.approx((0.50, 80))
    assert ob.depth(2) == {"bids": [(0.40, 100), (0.39, 50)], "asks": [(0.50, 80)]}
    ob.apply_delta("yes", 0.001, 5)  # deci-cent tick
    assert ob.depth(5)["bids"][-1] == (0.001, 5)
    ob.apply_delta("yes", 0.30, -1)
    assert not ob.valid


def test_walk():
    ob = OrderBook()
    ob.apply_snapshot([("no", 0.55, 30), ("no", 0.50, 80), ("no", 0.40, 100), ("yes", 0.40, 10), ("yes", 0.35, 20)])
    # buy YES: asks 0.45 x30, 0.50 x80, 0.60 x100
    assert ob.walk("yes", 0.50, 50) == pytest.approx((50, (30 * 0.45 + 20 * 0.50) / 50, 2))
    assert ob.walk("yes", 0.44, 50) == (0.0, pytest.approx(float("nan"), nan_ok=True), 0)
    f, px, used = ob.walk("yes", 1.0, 1000)
    assert f == 210 and used == 3
    # buy NO: takes YES bids, NO price = 1 - yes bid: 0.60 x10, 0.65 x20
    assert ob.walk("no", 0.65, 25) == pytest.approx((25, (10 * 0.60 + 15 * 0.65) / 25, 2))


# ---------------------------------------------------------------- replay on synthetic days

def write_day(cfg, day, book, control=None, ticker=None):
    d = cfg.paths.parquet_dir / day
    d.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(book, columns=["sending_ts_ms", "ticker", "kind", "side", "price", "qty", "sid", "seq"])
    df["recv_ts_ms"] = df["sending_ts_ms"]
    df["ts_ms"] = df["sending_ts_ms"]
    import pyarrow.parquet as pq
    pq.write_table(_table(df, BOOK_SCHEMA), d / "book_deltas.parquet")
    ctl = pd.DataFrame(control or [], columns=["recv_ts_ms", "sending_ts_ms", "type", "id", "sid", "seq",
                                               "market_tickers", "raw"])
    for c in ("recv_ts_ms", "sending_ts_ms", "id", "sid", "seq"):
        ctl[c] = ctl[c].astype("Int64")
    ctl["type"] = ctl["type"].astype(object)
    ctl["market_tickers"] = ctl["market_tickers"].astype(object)
    ctl.to_parquet(d / "control.parquet", index=False)
    tk = pd.DataFrame(ticker or [], columns=["ts_ms", "ticker", "yes_bid", "yes_ask"])
    tk["ts_ms"] = tk["ts_ms"].astype("int64")
    tk.to_parquet(d / "ticker.parquet", index=False)
    (d / "_manifest.json").write_text(json.dumps({"day": day}), encoding="utf-8")


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


def random_stream(rng, t0, n, ticker=A, sid=3, seq0=1):
    """Snapshot + n random deltas that never take a level below zero."""
    levels = {("yes", p): 0.0 for p in np.round(np.arange(0.30, 0.50, 0.01), 3)}
    levels.update({("no", p): 0.0 for p in np.round(np.arange(0.45, 0.65, 0.01), 3)})
    levels.update({("yes", 0.001): 0.0, ("no", 0.005): 0.0})
    keys = list(levels)
    rows, t, seq = [], t0, seq0
    for k in rng.choice(len(keys), 15, replace=False):
        side, p = keys[k]
        q = float(rng.integers(1, 500))
        levels[(side, p)] += q
        rows.append((t, ticker, "snapshot", side, p, q, sid, seq))
    for _ in range(n):
        t += int(rng.integers(0, 60))
        seq += 1
        side, p = keys[rng.integers(len(keys))]
        cur = levels[(side, p)]
        q = float(rng.integers(1, 300)) if (cur == 0 or rng.random() < 0.5) else -min(cur, float(rng.integers(1, 400)))
        q = round(q + rng.integers(0, 100) / 100, 2) if q > 0 else q
        levels[(side, p)] = round(cur + q, 2)
        rows.append((t, ticker, "delta", side, p, q, sid, seq))
    return rows, t, seq


def brute(rows, upto):
    ob = OrderBook()
    snap = [(s, p, q) for (t, tk, k, s, p, q, sid, sq) in rows if k == "snapshot" and t <= upto]
    ob.apply_snapshot(snap)
    for (t, tk, k, s, p, q, sid, sq) in rows:
        if k == "delta" and t <= upto:
            ob.apply_delta(s, p, q)
    return ob


def test_replay_matches_bruteforce(cfg):
    rng = np.random.default_rng(1)
    rows, tend, _ = random_stream(rng, OPEN_A + 1000, 3000)
    qt = sorted(int(x) for x in rng.integers(OPEN_A + 1000, tend + 100, 200))
    write_day(cfg, DAY, rows)
    queries = pd.DataFrame({"ts_ms": qt, "ticker": A})
    top, st, q, stats = replay_day(DAY, cfg, queries=queries, batch_rows=700)  # several batches
    assert stats["seq_gaps"] == 0 and stats["neg_level_events"] == 0
    assert top["valid"].all()
    assert (np.diff(top["ts_ms"]) > 0).all() and (top["ts_ms"] % 100 == 0).all()
    for i in rng.choice(len(top), 60, replace=False):
        r = top.iloc[i]
        ob = brute(rows, r["ts_ms"])
        dep = ob.depth(5)
        for lv in range(5):
            if lv < len(dep["bids"]):
                assert r[f"bid_px_{lv + 1}"] == pytest.approx(dep["bids"][lv][0])
                assert r[f"bid_qty_{lv + 1}"] == pytest.approx(dep["bids"][lv][1])
            else:
                assert np.isnan(r[f"bid_px_{lv + 1}"])
            if lv < len(dep["asks"]):
                assert r[f"ask_px_{lv + 1}"] == pytest.approx(dep["asks"][lv][0])
                assert r[f"ask_qty_{lv + 1}"] == pytest.approx(dep["asks"][lv][1])
    for i in range(len(q)):
        ob = brute(rows, q["ts_ms"].iloc[i])
        assert q["book_bid"].iloc[i] == pytest.approx(ob.best_yes_bid[0])
        assert q["book_bid_size"].iloc[i] == pytest.approx(ob.best_yes_bid[1])
        assert q["book_ask"].iloc[i] == pytest.approx(ob.best_yes_ask[0])
        assert q["book_valid"].iloc[i]
    # bins are causal: the row at ts_ms reflects exactly the events with t <= ts_ms
    r = top.iloc[len(top) // 2]
    assert r["bid_px_1"] == pytest.approx(brute(rows, r["ts_ms"]).best_yes_bid[0])


def _valid_at(top, ticker, t):
    g = top[(top["ticker"] == ticker) & (top["ts_ms"] <= t)]
    return bool(g["valid"].iloc[-1]) if len(g) else False


def test_seq_gap_invalidates_until_snapshot(cfg):
    t = OPEN_A + 5000
    rows = [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1),
            (t + 100, A, "delta", "yes", 0.41, 5.0, 3, 2),
            (t + 200, A, "delta", "yes", 0.42, 5.0, 3, 5),  # gap
            (t + 300, A, "delta", "yes", 0.43, 5.0, 3, 6),
            (t + 1000, A, "snapshot", "yes", 0.40, 10.0, 3, 1)]  # reconnect, sid reused
    write_day(cfg, DAY, rows)
    top, _, _, stats = replay_day(DAY, cfg)
    assert stats["seq_gaps"] == 1 and stats["new_connections"] == 1
    assert _valid_at(top, A, t + 100) and not _valid_at(top, A, t + 300) and _valid_at(top, A, t + 1000)
    assert top.iloc[-1]["bid_px_1"] == pytest.approx(0.40)


def test_ack_consumed_seq_is_not_a_gap(cfg):
    t = OPEN_A + 5000
    rows = [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1),
            (t + 100, A, "delta", "yes", 0.41, 5.0, 3, 2),
            (t + 300, A, "delta", "yes", 0.42, 5.0, 3, 4)]
    ctl = [(t + 150, t + 150, "ok", 4, 3, 3, f"{A},{B}", "")]
    write_day(cfg, DAY, rows, control=ctl)
    top, _, _, stats = replay_day(DAY, cfg)
    assert stats["seq_gaps"] == 0
    assert top["valid"].all()


def test_ack_from_another_connection_does_not_mask_seq(cfg):
    # seqs restart on every connection: an ack for (sid 3, seq 3) hours later must not make
    # the consecutive delta seq 3 here look like a gap
    t = OPEN_A + 5000
    rows = [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1),
            (t + 100, A, "delta", "yes", 0.41, 5.0, 3, 2),
            (t + 200, A, "delta", "yes", 0.42, 5.0, 3, 3)]
    ctl = [(t + 3_600_000, t + 3_600_000, "ok", 4, 3, 3, f"{A},{B}", "")]
    write_day(cfg, DAY, rows, control=ctl)
    top, _, _, stats = replay_day(DAY, cfg)
    assert stats["seq_gaps"] == 0 and top["valid"].all()


@pytest.mark.parametrize("t_jump, gap", [(OPEN_A + 900_000 + 800, 0), (OPEN_A + 900_000 + 5_000, 1)])
def test_unlogged_empty_snapshot_after_close(cfg, t_jump, gap):
    # older recorder days: the closing market's empty snapshot is missing, one seq skipped
    t = OPEN_A + 5000
    rows = [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1),
            (t_jump - 100, B, "delta", "yes", 0.41, 5.0, 3, 2),
            (t_jump, B, "delta", "yes", 0.42, 5.0, 3, 4)]
    write_day(cfg, DAY, rows)
    _, _, _, stats = replay_day(DAY, cfg)
    assert stats["seq_gaps"] == gap


def test_closing_market_snapshot_empty_mid_stream(cfg):
    t = OPEN_A + 5000
    rows = [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1),
            (t + 100, A, "delta", "yes", 0.41, 5.0, 3, 2),
            (t + 200, A, "snapshot_empty", None, None, None, 3, 3),  # in-sequence reset
            (t + 300, A, "delta", "no", 0.5, 4.0, 3, 4)]
    write_day(cfg, DAY, rows)
    top, _, _, stats = replay_day(DAY, cfg)
    assert stats["seq_gaps"] == 0 and stats["new_connections"] == 0
    last = top.iloc[-1]
    assert last["valid"] and np.isnan(last["bid_px_1"]) and last["ask_px_1"] == pytest.approx(0.5)


def test_merged_market_syncs_empty_only_before_open(cfg):
    t = OPEN_B - 60_000
    rows = [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1),
            (t + 600, A, "delta", "yes", 0.41, 1.0, 3, 3),  # seq 2 is the ack
            (OPEN_B + 20, B, "delta", "yes", 0.30, 7.0, 3, 4),
            (OPEN_B + 40, B, "delta", "no", 0.60, 9.0, 3, 5)]
    ctl = [(t + 500, t + 500, "ok", 4, 3, 2, f"{A},{B}", ""),
           (t + 500, t + 500, "ok", 4, 4, 77, f"{A},{B}", "")]  # trade-channel sid: ignored
    write_day(cfg, DAY, rows, control=ctl)
    top, _, _, stats = replay_day(DAY, cfg)
    assert stats["implicit_empty_syncs"] == 1 and stats["seq_gaps"] == 0
    last_b = top[top["ticker"] == B].iloc[-1]
    assert last_b["valid"] and last_b["bid_px_1"] == pytest.approx(0.30) and last_b["ask_px_1"] == pytest.approx(0.40)

    # same merge, but acked after B opened: book unknown -> invalid
    ctl_late = [(OPEN_B + 10, OPEN_B + 10, "ok", 4, 3, 2, f"{A},{B}", "")]
    write_day(cfg, DAY, rows, control=ctl_late)
    top, _, _, stats = replay_day(DAY, cfg)
    assert stats["implicit_empty_syncs"] == 0
    assert not top[top["ticker"] == B]["valid"].any()


def test_unsubscribe_and_negative_level_invalidate(cfg):
    t = OPEN_A + 5000
    rows = [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1),
            (t + 100, A, "delta", "yes", 0.4, -11.0, 3, 2)]  # below zero
    write_day(cfg, DAY, rows)
    top, _, _, stats = replay_day(DAY, cfg)
    assert stats["neg_level_events"] == 1 and not top.iloc[-1]["valid"]

    rows = [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1)]
    ctl = [(t + 500, t + 500, "unsubscribed", 5, 3, 2, "", "")]
    write_day(cfg, DAY, rows, control=ctl)
    top, _, _, _ = replay_day(DAY, cfg)
    assert _valid_at(top, A, t) and not _valid_at(top, A, t + 500)


def test_build_day_carries_state_and_checks_ticker(cfg):
    t = OPEN_A + 5000
    write_day(cfg, "2026-10-20", [(t, A, "snapshot", "yes", 0.4, 10.0, 3, 1),
                                  (t + 100, A, "snapshot", "no", 0.5, 10.0, 3, 1)])
    # next day continues on the same sid with no snapshot
    write_day(cfg, DAY, [(t + 10_000, A, "delta", "yes", 0.41, 3.0, 3, 2)],
              ticker=[(t + 10_000, A, 0.41, 0.50), (t + 10_050, A, 0.40, 0.50)])
    build_book_day("2026-10-20", cfg, log=lambda *_: None)
    stats = build_book_day(DAY, cfg, log=lambda *_: None)
    assert stats["carried_from_prev_day"] and stats["seq_gaps"] == 0
    assert stats["checks_valid"] == 2
    assert stats["agree_both"] == 0.5  # second ticker message disagrees on the bid
    top = pd.read_parquet(cfg.paths.parquet_dir / DAY / "book_top.parquet")
    assert top.iloc[-1]["valid"] and top.iloc[-1]["ask_px_1"] == pytest.approx(0.5)
