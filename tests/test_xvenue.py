"""Offline tests for kbt.xvenue: fee formulas and parsing of recorded API payloads (Dec 2026)."""
import pytest

from kbt.xvenue import fees, kalshi, limitless, myriad, polymarket
from kbt.xvenue.models import Market, flip_levels, iso_to_ms, sort_levels

# ---------- fees ----------

PM_FEE = {"enabled": True, "rate": 0.05, "exponent": 1, "taker_only": True}


def test_polymarket_fee_matches_doc_table():
    # 100 shares at 50c in a 0.05 category -> $1.25; 0.01 category -> $0.25
    assert fees.polymarket(100, 0.5, PM_FEE) == pytest.approx(1.25)
    assert fees.polymarket(100, 0.5, {**PM_FEE, "rate": 0.01}) == pytest.approx(0.25)
    assert fees.polymarket(100, 0.5, {**PM_FEE, "enabled": False}) == 0.0
    assert fees.polymarket(100, 0.5, {**PM_FEE, "rate": None}) is None
    assert fees.polymarket(1, 0.0001, PM_FEE) == 0.00001          # minimum fee
    assert fees.polymarket(100, 0.25, PM_FEE) == fees.polymarket(100, 0.75, PM_FEE)


def test_limitless_fee_matches_doc_examples():
    f = {"model": "new", "rate": 0.05}
    assert fees.limitless(100, 0.40, f) == pytest.approx(1.20)    # buy 100 at 40c: $40 + $1.20
    assert fees.limitless(100, 0.40, {"model": "legacy", "rate": 0.05}) is None
    assert fees.limitless(100, 0.40, {"model": "none", "rate": 0.05}) == 0.0


def test_myriad_fee_uses_per_cent_array():
    arr = [round(150 * min(p, 100 - p) / 50) for p in range(1, 101)]   # 1.5% * min(p, 1-p) / 0.5
    f = {"taker_bps_array": arr}
    assert fees.myriad(100, 0.50, f) == pytest.approx(0.015 * 50)
    assert fees.myriad(1.1116, 0.98, f) == pytest.approx(arr[97] / 1e4 * 1.1116 * 0.98)
    assert fees.myriad(10, 0.5, {"taker_bps": 100}) == pytest.approx(0.05)   # AMM flat bps


def test_predictfun_fee():
    assert fees.predictfun(100, 0.30, {"taker_bps": 200}) == pytest.approx(0.6)
    assert fees.predictfun(100, 0.70, {"taker_bps": 200}) == pytest.approx(0.6)


def test_kalshi_fee_reuses_kbt_fees():
    # 0.07 * 100 * 0.5 * 0.5 = 1.75, rounded up to the cent
    assert fees.kalshi(100, 0.5, {"multiplier": 1.0}) == pytest.approx(1.75)


def test_taker_fee_guards():
    assert fees.taker_fee("polymarket", 0, 0.5, PM_FEE) == 0.0
    assert fees.taker_fee("polymarket", 10, 1.5, PM_FEE) == 0.0


# ---------- helpers ----------

def test_iso_to_ms_handles_odd_fractions():
    assert iso_to_ms("2026-12-04T04:00:00Z") == 1796356800000
    assert iso_to_ms("2026-12-04T04:00:00.5Z") == 1796356800500
    assert iso_to_ms("2026-12-04T04:00:00.026746Z") == 1796356800026
    assert iso_to_ms("2026-12-04T04:00:00.1234567+00:00") == 1796356800123
    assert iso_to_ms(None) is None


def test_levels_sort_and_flip():
    bids, asks = sort_levels([(0.1, 5), (0.3, 1), (0.2, 0)], [(0.6, 2), (0.4, 3)])
    assert bids == [(0.3, 1.0), (0.1, 5.0)] and asks == [(0.4, 3.0), (0.6, 2.0)]
    nb, na = flip_levels(bids, asks)
    assert nb[0] == (0.6, 3.0) and na[0] == (0.7, 1.0)


# ---------- parsing (payloads trimmed from live responses) ----------

PM_EVENT = {
    "slug": "btc-updown-15m-1796355900", "title": "Bitcoin Up or Down - December 3, 10:45PM-11:00PM ET",
    "series": [{"slug": "btc-up-or-down-15m", "recurrence": "15m"}],
    "markets": [{
        "conditionId": "0x0171e2", "slug": "btc-updown-15m-1796355900",
        "question": "Bitcoin Up or Down - December 3, 10:45PM-11:00PM ET",
        "outcomes": "[\"Up\", \"Down\"]", "clobTokenIds": "[\"111\", \"222\"]",
        "eventStartTime": "2026-12-04T03:45:00Z", "endDate": "2026-12-04T04:00:00Z",
        "active": True, "closed": True, "feesEnabled": True,
        "feeSchedule": {"exponent": 1, "rate": 0.05, "takerOnly": True, "rebateRate": 0.2},
        "resolutionSource": "https://data.chain.link/streams/btc-usd-twap-60s-streams"}],
}


def test_polymarket_parse_market_and_trade():
    m = polymarket.parse_market(PM_EVENT["markets"][0], PM_EVENT)
    assert m.market_id == "0x0171e2" and m.series == "btc-up-or-down-15m"
    assert m.outcomes == ["Up", "Down"] and m.token_ids == ["111", "222"]
    assert m.open_ts_ms == 1796355900000 and m.close_ts_ms == 1796356800000
    assert m.status == "closed" and m.fee["rate"] == 0.05
    t = polymarket.parse_trade({"side": "BUY", "token_id": "222", "condition_id": "0x0171e2", "size": 100,
                                "price": 0.5, "timestamp": 1796356666, "outcome_index": 1,
                                "transaction_hash": "0xabc"}, m)
    assert (t.outcome, t.side, t.ts_ms, t.fee) == (1, "buy", 1796356666000, None)
    assert t.fee_est == pytest.approx(1.25) and t.notional == 50


def test_polymarket_multi_market_title_joins_event():
    ev = {"slug": "when-btc-150k", "title": "When will Bitcoin hit $150k?",
          "markets": [{"conditionId": "0x1", "groupItemTitle": "by December 31, 2026", "question": "q1"},
                      {"conditionId": "0x2", "groupItemTitle": "by March 31, 2027", "question": "q2"}]}
    m = polymarket.parse_market(ev["markets"][0], ev)
    assert m.title == "When will Bitcoin hit $150k? [by December 31, 2026]" and m.parent_id == "when-btc-150k"


LIM_MARKET = {
    "slug": "btc-up-or-down-15-min-1796356800", "stableSlug": "btc-15min-price",
    "title": "BTC Up or Down - 15 Min", "conditionId": "0x90fe",
    "tokens": {"yes": "1001", "no": "1002"}, "startAt": "2026-12-04T04:00:00.000Z",
    "expirationTimestamp": 1796357700000, "status": "FUNDED", "marketType": "single", "tradeType": "clob",
    "venue": {"exchange": "0x05c7", "feeModule": "0x7B6f", "feeModuleType": "COLLATERAL"},
    "settings": {"takerDelayMs": 500},
    "metadata": {"fee": True, "externalProvider": "polymarket", "externalSlug": "btc-updown-15m-1796356800"},
    "priceOracleMetadata": {"chainlinkStreamUrl": "https://data.chain.link/streams/btc-usd-twap-60s-streams"},
}


def test_limitless_parse_market_and_trade():
    m = limitless.parse_market(LIM_MARKET)
    assert m.market_id == m.slug and m.series == "btc-15min-price"
    assert m.external == {"polymarket": "btc-updown-15m-1796356800"}
    assert m.outcomes == ["Up", "Down"] and m.token_ids == ["1001", "1002"]
    assert m.open_ts_ms == 1796356800000 and m.fee["model"] == "new" and m.fee["taker_delay_ms"] == 500
    t = limitless.parse_trade({"createdAt": "2026-12-04T04:04:56.093Z", "matchedSize": "21000", "price": 0.748,
                               "side": 0, "tokenId": "1002", "txHash": "0xbc"}, m)
    assert (t.outcome, t.side, t.size) == (1, "buy", pytest.approx(0.021))
    assert t.fee_est == pytest.approx(0.05 * (1 - 0.748) * 0.021 * 0.748)


MYR_MARKET = {
    "id": 1237, "networkId": 56, "slug": "will-microstrategy-hold-over-1m-btc-before-2027",
    "title": "Will Strategy hold over 1M BTC before 2027?", "tradingModel": "ob", "state": "open",
    "expiresAt": "2027-01-01T04:59:00.000Z", "publishedAt": "2026-06-23T14:57:02.000Z",
    # real array (trimmed): 7 bps at 2c / 98c
    "fees": {"taker_fee_bps": 176, "taker_fee_bps_array": [3, 7] + [10] * 95 + [7, 3, 0]},
    "outcomes": [{"id": 1, "title": "No", "tokenId": "2475"}, {"id": 0, "title": "Yes", "tokenId": "2474"}],
    "externalSources": [{"providerName": "polymarket", "externalMarketId": "1553608"}],
}


def test_myriad_parse_market_and_trade():
    m = myriad.parse_market(MYR_MARKET)
    assert m.market_id == MYR_MARKET["slug"] and m.outcomes == ["Yes", "No"] and m.token_ids == ["2474", "2475"]
    assert m.external == {"polymarket": "1553608"} and myriad._ids(m) == (1237, 56)
    t = myriad.parse_trade({"price": "0.98", "amount": "1.11160000", "side": "sell", "outcome": 1,
                            "txHash": "0x69", "timestamp": 1794554663, "fees": {"total": "0.00076256"}}, m)
    assert t.fee == pytest.approx(0.00076256) and t.fee_est == pytest.approx(0.00076256, rel=1e-4)


def test_kalshi_parse_market_and_trade():
    raw = {"ticker": "KXBTC15M-26DEC032315-15", "event_ticker": "KXBTC15M-26DEC032315",
           "title": "BTC price up in next 15 mins?", "open_time": "2026-12-04T04:00:00Z",
           "close_time": "2026-12-04T04:15:00Z", "status": "active"}
    m = kalshi.parse_market(raw, {"ticker": "KXBTC15M", "fee_multiplier": 1, "fee_type": "quadratic"})
    assert m.series == "KXBTC15M" and m.close_ts_ms - m.open_ts_ms == 900_000
    t = kalshi.parse_trade({"ticker": m.market_id, "created_time": "2026-12-04T04:13:51.117Z",
                            "taker_outcome_side": "no", "yes_price_dollars": "0.0010",
                            "no_price_dollars": "0.9990", "count_fp": "250.00", "trade_id": "x"}, m)
    assert (t.outcome, t.price, t.size, t.side) == (1, 0.999, 250.0, "buy")
    assert t.fee_est == pytest.approx(0.02)   # 0.07*250*0.999*0.001 = 0.0175 -> rounded up to 0.02


def test_market_to_row_drops_raw():
    row = Market(venue="x", market_id="1", title="t", raw={"big": 1}).to_row()
    assert "raw" not in row and row["market_id"] == "1"
