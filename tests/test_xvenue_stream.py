"""Offline tests for kbt.xvenue.stream: local books, the arbitrage check, message handling, discovery."""
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from kbt.xvenue import limitless, match, predictfun, stream
from kbt.xvenue.models import Market

T0 = 1796356800000
SC = SimpleNamespace(levels=3, pre_open_s=600, post_close_s=30, discovery_s=15, relist_s=300, retry_missing_s=20,
                     flush_s=5, limitless_series=("btc-5min-price", "btc-hourly-price"), risky_assets=("btc",))
PM_FEE = {"enabled": True, "rate": 0.05, "exponent": 1}
LIM_FEE = {"model": "new", "rate": 0.05}
PF_FEE = {"taker_bps": 200}


def mk(venue, mid, fee, tokens=None, close_s=300):
    return Market(venue=venue, market_id=mid, title="Bitcoin Up or Down", slug=mid, outcomes=["Up", "Down"],
                  token_ids=tokens or [], open_ts_ms=T0, close_ts_ms=T0 + close_s * 1000, fee=fee, raw={})


def group(flip_lim=False, with_pf=False):
    pm = mk("polymarket", "0xpm", PM_FEE, ["111", "222"])
    out = [stream.Member("polymarket", pm, "0xpm", False, pm=pm),
           stream.Member("limitless", mk("limitless", "btc-5m", LIM_FEE), "0xpm", flip_lim, pm=pm)]
    if with_pf:
        out.append(stream.Member("predictfun", mk("predictfun", "777", PF_FEE), "0xpm", False, pm=pm))
    return out


@pytest.fixture
def st(tmp_path):
    s = stream.Stream(tmp_path, sc=SC, log=None, predictfun_on=False)
    yield s
    s.pool.shutdown()


def test_local_book_levels_and_change_detection():
    b = stream.LocalBook("polymarket", "m")
    b.replace([("0.40", "5"), ("0.41", "2"), ("0.10", "0")], [("0.45", "3")], 1, 2, "h")
    assert b.top(3) == (((0.41, 2.0), (0.40, 5.0)), ((0.45, 3.0),))
    assert b.changed(3) and not b.changed(3)
    b.set_level("bid", "0.30", "9", 3)                    # below the stored depth of 2? no: 3 levels kept
    assert b.changed(3)
    b.set_level("bid", "0.05", "1", 4)                    # 4th level: outside the top 3
    assert not b.changed(3)
    b.set_level("ask", "0.45", "0", 5)                    # level removed
    assert b.changed(3) and b.top(3)[1] == ()
    r = b.row(3)
    assert (r["bid_px_1"], r["bid_sz_3"], r["ask_px_1"], r["recv_ms"]) == (0.41, 9.0, None, 5)


def test_flip_top_is_the_mirror():
    bids, asks = ((0.52, 200.0),), ((0.54, 120.0),)
    assert stream.flip_top(bids, asks) == (((0.46, 120.0),), ((0.48, 200.0),))


def test_check_pair_worked_example():
    # Limitless YES ask 0.50, Polymarket YES bid 0.53: buy YES on Limitless + NO on Polymarket at 0.47
    lim = ("limitless", (((0.49, 100.0),), ((0.50, 10.0), (0.51, 50.0))), LIM_FEE)
    pm = ("polymarket", (((0.53, 30.0),), ((0.54, 100.0),)), PM_FEE)
    (yes_v, no_v, edge, shares, profit, cost, ypx, npx), = stream.check_pair(lim, pm)
    assert (yes_v, no_v, ypx, npx) == ("limitless", "polymarket", 0.50, 0.47)
    assert edge == pytest.approx(0.03 - 0.05 * 0.25 - 0.05 * 0.47 * 0.53, abs=1e-5)
    assert shares == 10.0                                  # the next Limitless level (0.51) is no longer profitable
    assert profit == pytest.approx(10 * edge, abs=1e-4)
    no_gap = ("polymarket", (((0.50, 30.0),), ((0.51, 100.0),)), PM_FEE)
    assert stream.check_pair(lim, no_gap) == []


def test_messages_update_books_and_log_opportunities(st):
    st.add_members(group())
    pm_book = {"event_type": "book", "asset_id": "111", "timestamp": "1000", "hash": "h",
               "bids": [{"price": "0.53", "size": "30"}], "asks": [{"price": "0.54", "size": "100"}]}
    st.handle_polymarket(json.dumps([pm_book, {**pm_book, "asset_id": "222"}]), 1001)
    st.handle_limitless_book({"marketSlug": "btc-5m", "version": 7, "timestamp": "2026-12-04T00:00:01.000Z",
                              "orderbook": {"bids": [{"price": 0.49, "size": 100_000_000}],
                                            "asks": [{"price": 0.50, "size": 10_000_000}]}}, 1002)
    assert len(st.books_sink.buf) == 2                     # the NO token's book is not stored
    (opp,) = st.opps_sink.buf
    assert (opp["buy_yes_on"], opp["buy_no_on"], opp["group"], opp["shares"]) == \
        ("limitless:btc-5m", "polymarket:0xpm", "A-crypto", 10.0)
    assert (opp["age_yes_ms"], opp["age_no_ms"]) == (0, 1)
    st.handle_polymarket(json.dumps({"event_type": "price_change", "timestamp": "1003", "price_changes": [
        {"asset_id": "111", "price": "0.53", "size": "0", "side": "BUY"},
        {"asset_id": "111", "price": "0.50", "size": "5", "side": "BUY"},
        {"asset_id": "222", "price": "0.47", "size": "0", "side": "SELL"}]}), 1004)
    assert len(st.books_sink.buf) == 3 and len(st.opps_sink.buf) == 2   # gap closed: one closing row
    assert st.opps_sink.buf[1]["shares"] == 0 and st.opps_sink.buf[1]["unit_edge"] is None
    assert not st.open_opps
    st.handle_limitless_book({"marketSlug": "btc-5m", "version": 8, "timestamp": "2026-12-04T00:00:02.000Z",
                              "orderbook": {"bids": [{"price": 0.48, "size": 100_000_000}],
                                            "asks": [{"price": 0.50, "size": 10_000_000}]}}, 1005)
    assert len(st.opps_sink.buf) == 2                                    # still closed: nothing logged
    st.handle_polymarket(json.dumps({"event_type": "last_trade_price", "asset_id": "222", "price": "0.47",
                                     "size": "5", "side": "BUY", "timestamp": "1005", "fee_rate_bps": "0",
                                     "transaction_hash": "0x1"}), 1006)
    assert st.trades_sink.buf[0]["outcome"] == 1


def test_flipped_member_and_risky_group(st):
    st.add_members(group(flip_lim=True, with_pf=True))
    pm_book = {"event_type": "book", "asset_id": "111", "timestamp": "1",
               "bids": [{"price": "0.53", "size": "30"}], "asks": [{"price": "0.54", "size": "100"}]}
    st.handle_polymarket(json.dumps(pm_book), 10)
    # Limitless outcome 0 is Polymarket's outcome 1: its own ask 0.40 is a PM-YES bid of 0.60 > PM ask 0.54,
    # so buy PM YES at 0.54 + Limitless outcome 0 (= PM NO) at 0.40
    st.handle_limitless_book({"marketSlug": "btc-5m", "orderbook": {"bids": [{"price": 0.38, "size": 20_000_000}],
                                                                    "asks": [{"price": 0.40, "size": 1_000_000}]}}, 11)
    assert [o["pair"] for o in st.opps_sink.buf] == ["limitless-polymarket"]
    assert st.opps_sink.buf[0]["buy_yes_on"] == "polymarket:0xpm"
    st.handle_predictfun({"topic": "predictOrderbook/777", "data": {"marketId": 777, "updateTimestampMs": 12,
                                                                    "bids": [[0.60, 50]], "asks": [[0.62, 50]]}}, 12)
    groups = {o["pair"]: o["group"] for o in st.opps_sink.buf}
    assert groups["polymarket-predictfun"] == "risky-crypto"


def test_drop_after_close_and_watch_window(st):
    st.add_members(group())
    assert len(st.watching("limitless", T0 - 601_000)) == 0 and len(st.watching("limitless", T0 - 599_000)) == 1
    assert st.drop_finished(T0 + 300_000 + 29_000) == []
    assert len(st.drop_finished(T0 + 300_000 + 31_000)) == 2 and not st.pm_assets and not st.groups


def test_sinks_and_pairs_file(st, tmp_path):
    st.add_members(group())
    st.add_members(group())                                # already known: nothing new
    pairs = pd.read_csv(tmp_path / "pairs.csv")
    assert list(pairs.member_id) == ["polymarket:0xpm", "limitless:btc-5m"]
    assert list(pairs.group) == ["A-crypto", "A-crypto"]
    b = stream.LocalBook("polymarket", "m")
    b.replace([(0.4, 1)], [(0.6, 1)], T0, None)
    b.changed(3)
    st.books_sink.add(b.row(3))
    st.flush()
    assert len(pd.read_csv(tmp_path / "2026-12-04" / "books.csv.gz")) == 1


def test_window_starts():
    assert stream.window_starts(1000, 300, 600) == [900, 1200, 1500]


def test_discovery_builds_slugs_from_the_clock(monkeypatch):
    asked = []

    def get_market(slug):
        asked.append(slug)
        if slug == "btc-up-or-down-5-min-1796356800":
            return mk("limitless", slug, LIM_FEE)
        raise RuntimeError("HTTP 404 for ... not found")

    monkeypatch.setattr(limitless, "iter_markets", lambda **kw: iter(()))
    monkeypatch.setattr(limitless, "get_market", get_market)
    pm = mk("polymarket", "0xpm", PM_FEE, ["1", "2"])
    monkeypatch.setattr(match, "match_market",
                        lambda m, r=None: match.Pair(pm, m, "updown_fields", "equivalent", False,
                                                     {"source": True, "window": True, "outcomes": True}, []))
    monkeypatch.setattr(stream.survey, "tier", lambda p: "A")
    monkeypatch.setattr(stream.time, "time", lambda: 1796356800 + 10)
    d = stream.Discovery(SC, predictfun_on=False, log=lambda *_: None)
    out = d.run_once()
    assert [m.member_id for m in out] == ["polymarket:0xpm", "limitless:btc-up-or-down-5-min-1796356800"]
    assert "btc-up-or-down-5-min-1796357100" in asked and "btc-hourly-price" in asked
    asked.clear()
    assert d.run_once() == [] and asked == []              # matched ones are skipped, 404s wait retry_missing_s


def test_no_opportunities_after_close(st):
    st.add_members(group())
    after = T0 + 300_000
    pm_book = {"event_type": "book", "asset_id": "111", "timestamp": "1", "hash": "h",
               "bids": [{"price": "0.53", "size": "30"}], "asks": [{"price": "0.54", "size": "100"}]}
    lim = {"marketSlug": "btc-5m", "version": 7, "timestamp": "2026-12-04T00:00:01.000Z",
           "orderbook": {"bids": [{"price": 0.49, "size": 100_000_000}],
                         "asks": [{"price": 0.50, "size": 10_000_000}]}}
    st.handle_polymarket(json.dumps(pm_book), after - 2)
    st.handle_limitless_book(lim, after - 1)
    assert len(st.opps_sink.buf) == 1                      # open while both markets trade
    st.handle_polymarket(json.dumps({**pm_book, "bids": [{"price": "0.99", "size": "9"}]}), after)
    assert len(st.opps_sink.buf) == 2 and st.opps_sink.buf[1]["shares"] == 0   # closed at the market close
    st.handle_limitless_book({**lim, "version": 8}, after + 5)
    assert len(st.opps_sink.buf) == 2 and len(st.books_sink.buf) == 3          # books still recorded


def test_deep_level_change_skips_top_rebuild():
    b = stream.LocalBook("polymarket", "m")
    b.replace([(0.50, 1), (0.49, 1), (0.48, 1)], [(0.51, 1), (0.52, 1), (0.53, 1)], 1)
    assert b.changed(2)
    b.set_level("bid", 0.40, 5, 2)                         # behind the 2 shown bids
    b.set_level("ask", 0.60, 5, 2)
    assert not b.dirty and not b.changed(2)
    b.set_level("bid", 0.49, 3, 3)                         # a shown level
    assert b.changed(2) and b.last_top[0] == ((0.50, 1), (0.49, 3))
    b.set_level("bid", 0.50, 0, 4)                         # removing the best pulls 0.48 into view
    assert b.changed(2) and b.last_top[0] == ((0.49, 3), (0.48, 1))


def test_paper_trading_fills_by_delay(tmp_path):
    sc = SimpleNamespace(**{**vars(SC), "paper_series": ("btc-5min-price",), "paper_delays_s": (0, 0.5, 1, 2)})
    s = stream.Stream(tmp_path, sc=sc, log=None, predictfun_on=False)
    members = group()
    members[1].market.series = "btc-5min-price"
    s.add_members(members)
    t = 10_000
    pm = {"event_type": "book", "asset_id": "111", "timestamp": "1", "hash": "h",
          "bids": [{"price": "0.53", "size": "30"}], "asks": [{"price": "0.54", "size": "100"}]}
    lim = {"marketSlug": "btc-5m", "version": 7, "timestamp": "2026-12-04T00:00:01.000Z",
           "orderbook": {"bids": [{"price": 0.49, "size": 100_000_000}], "asks": [{"price": 0.50, "size": 10_000_000}]}}
    s.handle_polymarket(json.dumps(pm), t - 5)
    s.handle_limitless_book(lim, t)                          # opens: YES on Limitless at 0.50, NO on Polymarket
    first = s.opps_sink.buf[-1]
    deeper = {**lim, "orderbook": {**lim["orderbook"], "asks": [{"price": 0.50, "size": 20_000_000}]}}
    s.handle_limitless_book(deeper, t + 700)                 # same prices, twice the size
    gone = {**lim, "orderbook": {**lim["orderbook"], "asks": [{"price": 0.60, "size": 20_000_000}]}}
    s.handle_limitless_book(gone, t + 1500)                  # closes after 1.5 s
    (row,) = s.paper_sink.buf
    assert row["duration_s"] == 1.5 and row["series"] == "btc-5min-price" and row["updates"] == 1
    assert row["open_shares"] == first["shares"] == 10.0 and row["open_profit"] == first["profit"]
    assert (row["d0_filled"], row["d0.5_filled"], row["d1_filled"], row["d2_filled"]) == (True, True, True, False)
    assert row["d0.5_shares"] == 10.0 and row["d1_shares"] == 20.0      # the 1 s bot saw the deeper book
    assert row["d1_profit"] == pytest.approx(2 * row["d0_profit"])
    tot = s.paper_total
    assert tot["<0.5s n"] == 0 and tot[">=0.5s n"] == tot[">=1s n"] == 1 and tot[">=2s n"] == 0
    assert tot[">=1s"] == pytest.approx(first["profit"])
    s.pool.shutdown()


def test_paper_ignores_other_series_and_cuts_on_drop(tmp_path):
    sc = SimpleNamespace(**{**vars(SC), "paper_series": ("btc-15min-price",), "paper_delays_s": (0, 1)})
    s = stream.Stream(tmp_path, sc=sc, log=None, predictfun_on=False)
    members = group()
    members[1].market.series = "btc-5min-price"              # not paper traded
    s.add_members(members)
    pm = {"event_type": "book", "asset_id": "111", "timestamp": "1", "hash": "h",
          "bids": [{"price": "0.53", "size": "30"}], "asks": [{"price": "0.54", "size": "100"}]}
    s.handle_polymarket(json.dumps(pm), 1)
    s.handle_limitless_book({"marketSlug": "btc-5m", "version": 7, "timestamp": "2026-12-04T00:00:01.000Z",
                             "orderbook": {"bids": [{"price": 0.49, "size": 1e8}],
                                           "asks": [{"price": 0.50, "size": 1e7}]}}, 2)
    assert s.opps_sink.buf and not s.paper_eps
    members[1].market.series = "btc-15min-price"
    s.open_opps.clear()
    s.handle_limitless_book({"marketSlug": "btc-5m", "version": 8, "timestamp": "2026-12-04T00:00:02.000Z",
                             "orderbook": {"bids": [{"price": 0.49, "size": 1e8}],
                                           "asks": [{"price": 0.50, "size": 2e7}]}}, 3)
    assert len(s.paper_eps) == 1
    s.drop_finished(T0 + 400_000)                            # market over: the open episode is cut, not counted
    (row,) = s.paper_sink.buf
    assert row["close_ms"] is None and not s.paper_eps and s.paper_total[">=1s n"] == 0
    s.pool.shutdown()


def test_paper_report_reads_sink_output(tmp_path):
    from kbt.xvenue import paper
    sc = SimpleNamespace(**{**vars(SC), "paper_series": ("btc-5min-price",), "paper_delays_s": (0, 0.5, 1, 2)})
    s = stream.Stream(tmp_path, sc=sc, log=None, predictfun_on=False)
    members = group()
    members[1].market.series = "btc-5min-price"
    s.add_members(members)
    t = T0 + 10_000
    s.handle_polymarket(json.dumps({"event_type": "book", "asset_id": "111", "timestamp": "1", "hash": "h",
                                    "bids": [{"price": "0.53", "size": "30"}],
                                    "asks": [{"price": "0.54", "size": "100"}]}), t - 5)
    lim = {"marketSlug": "btc-5m", "version": 7, "timestamp": "2026-12-04T00:00:01.000Z",
           "orderbook": {"bids": [{"price": 0.49, "size": 1e8}], "asks": [{"price": 0.50, "size": 1e7}]}}
    s.handle_limitless_book(lim, t)
    s.handle_limitless_book({**lim, "orderbook": {**lim["orderbook"], "asks": [{"price": 0.6, "size": 1e7}]}}, t + 1200)
    for i in range(30):
        s.events_sink.add({"recv_ms": t + i * 60_000, "venue": "system", "event": "heartbeat", "detail": None})
    s.flush()
    s.pool.shutdown()
    p, hours, n_cut = paper.load(tmp_path)
    assert len(p) == 1 and hours == 0.5 and n_cut == 0
    text = paper.report(p, hours, n_cut, (0, 0.5, 1, 2))
    assert ">=1s" in text and "btc-5min-price" in text and "per hour" in text
    print(text)
