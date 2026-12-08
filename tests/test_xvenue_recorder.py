"""Offline tests for kbt.xvenue.recorder: rows, scheduling, the writer, and a poll with fake venues."""
import gzip
from collections import Counter
from types import SimpleNamespace

import pandas as pd
import pytest

from kbt.xvenue import match, polymarket, predictfun, recorder
from kbt.xvenue.models import Book, Market

T0 = 1796356800000          # 2026-12-04 00:00 UTC
STREAM = "https://data.chain.link/streams/btc-usd-twap-60s-streams"
RULES = "Up if the Chainlink BTC/USD TWAP is greater than or equal to the price at the beginning."

RC = SimpleNamespace(tiers=("A", "A-sports"), refresh_s=300, fast_refresh_s=30, fast_max_duration_s=3600,
                     fast_interval_s=5, slow_interval_s=60, pre_open_s=120, batch=5, levels=3, flush_s=10)


def pm(close_s=900, **kw):
    d = dict(venue="polymarket", market_id="0xabc", title="Bitcoin Up or Down", slug="btc-updown-15m-1796356800",
             outcomes=["Up", "Down"], token_ids=["111", "222"], open_ts_ms=T0, close_ts_ms=T0 + close_s * 1000,
             resolution_source=STREAM, rules=RULES, fee={"rate": 0.07},
             raw={"_series": {"slug": "btc-up-or-down-15m", "recurrence": "15m"}, "createdAt": "2026-12-03T00:00:00Z"})
    d.update(kw)
    return Market(**d)


def lim(close_s=900, **kw):
    d = dict(venue="limitless", market_id="btc-15m-1", title="BTC Up or Down - 15 Min", slug="btc-15m-1",
             outcomes=["Up", "Down"], open_ts_ms=T0, close_ts_ms=T0 + close_s * 1000, resolution_source=STREAM,
             rules=RULES, series="btc-15min-price", raw={"automationType": "lumy"})
    d.update(kw)
    return Market(**d)


def watch(close_s=900, **kw):
    a, b = pm(close_s, **kw), lim(close_s)
    rel, flip, checks, issues = match.compare(a, b)
    return recorder.make_watch(match.Pair(a, b, "published_link", rel, flip, checks, issues), "A", RC)


@pytest.fixture
def rec(tmp_path, monkeypatch):
    monkeypatch.setattr(predictfun, "has_key", lambda: False)
    r = recorder.Recorder(tmp_path, rc=RC, log=None)
    yield r
    r.pool.shutdown()


def test_book_row_pads_levels():
    b = Book("limitless", "m", 0, [(0.5, 10.0)], [(0.52, 3.0), (0.53, 4.0), (0.6, 1.0), (0.7, 9.0)], 123)
    r = recorder.book_row(b, "limitless:m", 1, 2, 3)
    assert list(r) == recorder.book_cols(3)
    assert (r["bid_px_1"], r["bid_sz_1"], r["bid_px_2"]) == (0.5, 10.0, None)
    assert (r["ask_px_3"], r["n_asks"], r["venue_ts_ms"]) == (0.6, 4, 123)


def test_fast_and_live_windows():
    w = watch(900)
    assert w.fast and w.pair_id == "limitless:btc-15m-1"
    t0 = T0 / 1000
    assert not w.live(t0 - 121, RC.pre_open_s)          # too early
    assert w.live(t0 - 119, RC.pre_open_s)              # pre-open window
    assert w.live(t0 + 899, RC.pre_open_s) and w.done(t0 + 900)
    game = watch(900, raw={"_event_tags": ["sports", "nba"], "_series": {}})
    assert not game.fast and game.live(t0 - 86400, RC.pre_open_s)   # games trade long before tip-off
    slow = watch(86400)
    assert not slow.fast and slow.live(t0 - 10 * 86400, RC.pre_open_s)   # slow pairs: any time before close


def test_due_orders_and_prunes(rec):
    t0 = T0 / 1000
    for i, c in enumerate((900, 1800)):
        w = watch(c)
        w.pair.other.market_id = f"m{i}"
        w.next_due = t0 + i
        rec.pending.put(w)
    assert len(rec.drain()) == 2 and rec.drain() == []
    assert [w.pair_id for w in rec.due(t0 + 5)] == ["limitless:m0", "limitless:m1"]
    assert rec.due(t0 + 5, limit=1)[0].pair_id == "limitless:m0"
    assert rec.prune(t0 + 900) == ["limitless:m0"] and list(rec.watches) == ["limitless:m1"]


def test_writer_appends_gzip_members_and_pairs_once(tmp_path):
    wr = recorder.Writer(tmp_path, 2)
    b = Book("polymarket", "0xabc", 0, [(0.4, 1.0)], [(0.6, 2.0)])
    wr.add_rows([recorder.book_row(b, "p", T0, T0 + 5, 2)])
    assert wr.flush() == 1
    wr.add_rows([recorder.book_row(b, "p", T0 + 86_400_000, T0 + 86_400_005, 2),
                 recorder.book_row(b, "p", T0 + 10, T0 + 15, 2)])
    wr.flush()
    df = pd.read_csv(wr.path_for("2026-12-04"), compression="gzip")
    assert len(df) == 2 and list(df.columns) == recorder.book_cols(2)
    assert len(pd.read_csv(wr.path_for("2026-12-05"))) == 1
    row = recorder.pair_row(watch(), T0)
    assert wr.add_pair(row) and not wr.add_pair(row)
    assert not recorder.Writer(tmp_path, 2).add_pair(row)     # survives a restart
    pairs = pd.read_csv(tmp_path / "pairs.csv")
    assert list(pairs.columns) == recorder.PAIR_COLS and pairs.loc[0, "pm_token_1"] == 222


def test_poll_fetches_both_venues(rec, monkeypatch):
    calls = []

    def books(markets):
        calls.append([m.market_id for m in markets])
        return [Book("polymarket", m.market_id, i, [(0.49, 5.0)], [(0.51, 5.0)], 99)
                for m in markets for i in (0, 1)]

    monkeypatch.setattr(polymarket, "get_books", books)
    monkeypatch.setitem(recorder.BOOK_FETCH, "limitless",
                        lambda m: [Book("limitless", m.market_id, 0, [(0.48, 1.0)], [(0.53, 2.0)])])
    w = watch()
    rows = rec.poll([w])
    assert calls == [["0xabc"]]
    assert sorted((r["venue"], r["outcome"]) for r in rows) == [("limitless", 0), ("polymarket", 0), ("polymarket", 1)]
    assert {r["pair_id"] for r in rows} == {w.pair_id} and w.polls == 1 and w.next_due > 0

    def boom(m):
        raise RuntimeError("down")

    monkeypatch.setitem(recorder.BOOK_FETCH, "limitless", boom)
    rows = rec.poll([w])
    assert len(rows) == 2 and w.errors == 1 and rec.stats["limitless_errors"] == 1
    rec.watches[w.pair_id] = w
    for _ in range(recorder.MAX_CONSEC_ERRORS - 1):
        rec.poll([w])
    assert rec.prune(T0 / 1000) == [w.pair_id]           # dropped after repeated failures


def test_consider_keeps_target_tiers_once(rec, monkeypatch):
    good, manual = lim(), lim(market_id="btc-15m-2", raw={"automationType": "manual"})
    monkeypatch.setattr(match, "find_polymarket", lambda m, r=None: (pm(), "published_link"))
    monkeypatch.setattr(recorder, "now_ms", lambda: T0)
    assert rec.consider([good, manual], None) == 1           # the manual one is tier B
    assert rec.consider([good, manual], None) == 0           # both already seen
    assert rec.fast_series == {"btc-15min-price"}
    closed = lim(market_id="old", close_s=-60)
    assert rec.consider([closed], None) == 0


def test_get_books_maps_tokens(monkeypatch):
    m = pm()
    payload = [{"asset_id": "222", "bids": [{"price": "0.01", "size": "5"}, {"price": "0.4", "size": "2"}],
                "asks": [{"price": "0.6", "size": "1"}], "timestamp": "7"},
               {"asset_id": "999", "bids": [], "asks": []}]
    monkeypatch.setattr(polymarket, "_c", lambda: SimpleNamespace(post=lambda url, body: payload))
    (b,) = polymarket.get_books([m])
    assert (b.market_id, b.outcome, b.best_bid, b.best_ask, b.ts_ms) == ("0xabc", 1, 0.4, 0.6, 7)


def myr(**kw):
    d = dict(venue="myriad", market_id="who-wins-mls-charlotte", title="Will Charlotte FC win the 2026 MLS Cup?",
             outcomes=["Yes", "No"], open_ts_ms=T0, close_ts_ms=T0 + 30 * 86_400_000,
             rules="Resolves Yes if Charlotte FC wins the 2026 MLS Cup.", raw={"topics": ["Sports"], "id": 1,
                                                                             "networkId": 56})
    d.update(kw)
    return Market(**d)


def test_skip_crypto_keeps_daily_stocks(rec, monkeypatch):
    rec.skip_crypto = True
    monkeypatch.setattr(recorder, "now_ms", lambda: T0)
    spy_pm = pm(close_s=86400, market_id="0xspy", slug="spy-up-or-down-on-december-4-2026",
                title="SPY Up or Down on December 4?", raw={"_series": {"slug": "spy-daily-up-down"}})
    spy_lim = lim(close_s=86400, market_id="spy-daily", slug="spy-daily-up-or-down-p-1", title="SPY Up or Down - Daily",
                  series="spy-daily-price", raw={"automationType": "lumy", "priceOracleMetadata": {"ticker": "SPY"}})
    btc_lim = lim(raw={"automationType": "lumy", "priceOracleMetadata": {"ticker": "BTC"}})
    found = {"spy-daily": spy_pm, "btc-15m-1": pm()}
    monkeypatch.setattr(match, "find_polymarket", lambda m, r=None: (found[m.market_id], "published_link"))
    assert rec.consider([btc_lim, spy_lim], None) == 1
    assert rec.pending.get_nowait().pair.other.market_id == "spy-daily"


def test_title_distance_rejects_other_team_and_numbers():
    pmq = lambda q: Market(venue="polymarket", market_id=q, title=q, raw={"question": q})
    m = myr(title="Will FC Cincinnati win the 2026 MLS Cup?")
    assert match.title_distance(pmq("Will FC Cincinnati win the 2026 MLS Cup?"), m) == 0
    assert match.title_distance(pmq("Will Charlotte FC win the 2026 MLS Cup?"), m) == 2
    assert match.title_distance(pmq("Will Cincinnati win the 2026 MLS Cup?"), m) == 1      # "FC" only
    assert match.title_distance(pmq("Will FC Cincinnati win the 2027 MLS Cup?"), m) is None


def test_search_polymarket_picks_exact_team(monkeypatch):
    names = ["Charlotte FC", "FC Cincinnati", "FC Dallas"]
    markets = [Market(venue="polymarket", market_id=f"0x{i}", title=f"MLS Cup Winner 2026 [{n}]", status="open",
                      raw={"question": f"Will {n} win the 2026 MLS Cup?"}) for i, n in enumerate(names)]
    r = match.Resolver()
    monkeypatch.setattr(polymarket, "_c", lambda: SimpleNamespace(
        get=lambda url, params=None: {"events": [{"slug": "mls-cup-winner-2026", "closed": False}]}))
    monkeypatch.setattr(r, "event_markets", lambda slug: markets)
    assert match.search_polymarket(myr(title="Will FC Cincinnati win the 2026 MLS Cup?"), r).market_id == "0x1"
    assert match.search_polymarket(myr(title="Will Austin FC win the 2026 MLS Cup?"), r) is None


def test_fast_first_and_batch_per_venue(rec):
    t0 = T0 / 1000
    for i in range(7):                                    # a backlog of slow Predict.fun pairs, long overdue
        w = watch(86400)
        w.pair.other = Market(**{**w.pair.other.__dict__, "venue": "predictfun", "market_id": f"pf{i}"})
        w.next_due = t0 - 1000 + i
        rec.watches[w.pair_id] = w
    for i in range(2):                                    # two fast Limitless pairs, just due
        w = watch(900)
        w.pair.other.market_id = f"f{i}"
        w.next_due = t0
        rec.watches[w.pair_id] = w
    due = rec.due(t0 + 1)
    assert [w.fast for w in due[:2]] == [True, True] and not due[2].fast
    batch = rec.next_batch(t0 + 1)
    assert Counter(w.pair.other.venue for w in batch) == {"limitless": 2, "predictfun": RC.batch}
