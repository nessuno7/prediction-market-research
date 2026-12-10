"""Offline tests for kbt.xvenue.live: planning, limits, execution with fake venues, settlement, response
parsing and credential handling. No network, no SDKs, no orders."""
import asyncio
import csv
import gzip
import json
from types import SimpleNamespace

import pytest

from kbt.xvenue import stream
from kbt.xvenue.live import bot as botmod
from kbt.xvenue.live import creds as credmod
from kbt.xvenue.live.venues import DryVenue, Fill, LimitlessVenue, PolymarketVenue, now_ms
from kbt.xvenue.models import Market

PM_FEE = {"enabled": True, "rate": 0.05, "exponent": 1}
LIM_FEE = {"model": "new", "rate": 0.05}
SC = SimpleNamespace(levels=3, pre_open_s=600, post_close_s=30, discovery_s=15, relist_s=300, retry_missing_s=20,
                     flush_s=5, limitless_series=("btc-5min-price",), risky_assets=("btc",), paper_series=(),
                     paper_delays_s=())
QUIET = lambda *_: None


def members(flip=False, close_in_s=300):
    close = now_ms() + close_in_s * 1000
    pm = Market(venue="polymarket", market_id="0xpm", title="BTC", slug="btc-updown-5m-1", outcomes=["Up", "Down"],
                token_ids=["P0", "P1"], open_ts_ms=close - 300_000, close_ts_ms=close, fee=PM_FEE, raw={})
    lm = Market(venue="limitless", market_id="btc-5m", title="BTC", slug="btc-5m", outcomes=["Up", "Down"],
                token_ids=["L0", "L1"], open_ts_ms=close - 300_000, close_ts_ms=close, fee=LIM_FEE, raw={},
                series="btc-5min-price")
    return [stream.Member("polymarket", pm, "0xpm", False, pm=pm), stream.Member("limitless", lm, "0xpm", flip, pm=pm)]


def books(s, pm_bid=0.56, lim_ask=0.50, lim_size=10):
    """Limitless YES ask 0.50 x 10 and Polymarket YES bid 0.56: buy YES on Limitless + NO on Polymarket at 0.44."""
    t = now_ms()
    pm = {"event_type": "book", "asset_id": "P0", "timestamp": "1", "hash": "h",
          "bids": [{"price": str(pm_bid), "size": "30"}], "asks": [{"price": "0.60", "size": "100"}]}
    s.handle_polymarket(json.dumps(pm), t - 5)
    s.handle_limitless_book({"marketSlug": "btc-5m", "version": 7, "timestamp": "2026-12-04T00:00:01.000Z",
                             "orderbook": {"bids": [{"price": 0.45, "size": 1e8}],
                                           "asks": [{"price": lim_ask, "size": lim_size * 1e6}]}}, t)


ORDER = []                                                         # (venue, side) in the order sent


class FakeVenue:
    def __init__(self, name, buy_shares=None, sell_shares=None, unknown=False, sell_seq=None, claims=()):
        self.name, self.buy_shares, self.sell_shares, self.unknown = name, buy_shares, sell_shares, unknown
        self.sell_seq = list(sell_seq or [])                       # shares each successive sell fills
        self.buys, self.sells, self.claims, self.claim_calls = [], [], list(claims), 0

    async def claim(self, done=()):
        self.claim_calls += 1
        return [c for c in self.claims if c[0] not in done]

    async def start(self):
        pass

    async def close(self):
        pass

    async def prepare(self, slug):
        pass

    async def cash(self):
        return 50.0

    async def buy(self, leg):
        ORDER.append((self.name, "BUY"))
        self.buys.append(leg)
        q = leg.shares if self.buy_shares is None else self.buy_shares
        return Fill(self.name, "BUY", leg.token, q, q * leg.max_price, status="ok", unknown=self.unknown)

    async def sell(self, token, shares, min_price, slug=None):
        self.sells.append((token, shares, min_price, slug))
        q = self.sell_seq.pop(0) if self.sell_seq else (shares if self.sell_shares is None else self.sell_shares)
        return Fill(self.name, "SELL", token, q, q * min_price, status="ok")


def make_bot(tmp_path, venues, close_in_s=300, cash=None, **lim):
    b = botmod.Bot(venues, botmod.Limits(**lim), live=False, root=tmp_path, log=QUIET)
    b.cash = cash or {"polymarket": 50.0, "limitless": 50.0}
    b.stream = stream.Stream(tmp_path / "stream", sc=SC, log=None, record=False, on_opp=b.on_opp)
    b.stream.add_members(members(close_in_s=close_in_s))
    return b


def trade_with(tmp_path, venues, **kw):
    """Run one opportunity through a bot with these venues; returns the bot."""
    book_kw = {k: kw.pop(k) for k in ("lim_size",) if k in kw}

    async def go():
        b = make_bot(tmp_path, venues, **kw)
        books(b.stream, **book_kw)
        while b.tasks:
            await asyncio.wait(set(b.tasks))
        b.stream.pool.shutdown()
        return b
    return asyncio.run(go())


def read(root, name):
    out = []
    for p in sorted(root.glob(f"*/{name}.csv.gz")):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            out += list(csv.DictReader(f))
    return out


# ---------- planning ----------

def test_plan_trade_respects_budget_and_min_edge():
    no_fee = lambda p: 0.0
    p = botmod.plan_trade([(0.50, 100)], [(0.40, 100)], no_fee, no_fee, max_usd=9.0, min_edge=0.01)
    assert p.shares == 10.0 and p.cost == pytest.approx(9.0) and p.profit == pytest.approx(1.0)
    # second level's edge 1 - 0.55 - 0.44 = 0.01 is thinner than min_edge 0.02: stop after the first level
    p = botmod.plan_trade([(0.50, 3), (0.55, 50)], [(0.40, 3), (0.44, 50)], no_fee, no_fee, 100, 0.02)
    assert p.shares == 3 and (p.yes_max, p.no_max) == (0.50, 0.40)
    p = botmod.plan_trade([(0.50, 3.337)], [(0.40, 9)], no_fee, no_fee, 100, 0.0)
    assert p.shares == 3.33                                       # floored to 0.01
    assert botmod.plan_trade([(0.60, 5)], [(0.45, 5)], no_fee, no_fee, 100, 0.0) is None


def test_token_for_follows_flip():
    m = members(flip=True)[1]
    assert botmod.token_for(m, "yes") == "L1" and botmod.token_for(m, "no") == "L0"
    m = members()[1]
    assert botmod.token_for(m, "yes") == "L0" and botmod.token_for(m, "no") == "L1"


# ---------- the bot on a live stream ----------

def test_dry_run_trades_once_per_episode_and_settles(tmp_path, monkeypatch):
    async def go():
        b = make_bot(tmp_path, {n: DryVenue(n, 50.0) for n in ("polymarket", "limitless")})
        books(b.stream)
        while b.tasks:
            await asyncio.wait(set(b.tasks))
        books(b.stream, lim_size=12)                              # same episode, deeper: no second trade
        while b.tasks:
            await asyncio.wait(set(b.tasks))
        b.stream.pool.shutdown()
        return b
    b = asyncio.run(go())
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["result"] == "hedged"
    assert (r["yes_venue"], r["no_venue"], r["yes_token"], r["no_token"]) == ("limitless", "polymarket", "L0", "P1")
    assert float(r["plan_shares"]) == 10.0 and float(r["plan_no_max"]) == pytest.approx(0.44)
    (t,) = b.state["open"]
    assert t["legs"][0][:3] == ["limitless", "btc-5m", 0] and t["legs"][1][:3] == ["polymarket", "0xpm", 1]
    # settle: Up wins on both venues -> the Limitless YES leg pays 10, the Polymarket NO leg pays 0
    t["close_ms"] = now_ms() - 120_000
    monkeypatch.setattr(botmod, "winner", lambda venue, mid: 0)
    asyncio.run(b.settle_once())
    assert b.state["open"] == []
    assert b.state["realized_today"] == pytest.approx(10 - t["cost"])
    (s,) = read(tmp_path / "dry", "settled")
    assert (s["yes_won"], s["no_won"]) == ("True", "False")


def test_resolution_mismatch_shows_as_loss(tmp_path, monkeypatch):
    b = trade_with(tmp_path, {n: DryVenue(n, 50.0) for n in ("polymarket", "limitless")})
    (t,) = b.state["open"]
    t["close_ms"] = now_ms() - 120_000
    # Down on Limitless (our YES leg loses) and Up on Polymarket (our NO leg loses): nothing paid
    monkeypatch.setattr(botmod, "winner", lambda venue, mid: 1 if venue == "limitless" else 0)
    asyncio.run(b.settle_once())
    assert b.state["realized_today"] == pytest.approx(-t["cost"])


def test_limitless_first_then_polymarket_hedges_its_fill(tmp_path):
    ORDER.clear()
    v = {"polymarket": FakeVenue("polymarket"), "limitless": FakeVenue("limitless", buy_shares=8.0)}
    trade_with(tmp_path, v, together=False)
    assert ORDER == [("limitless", "BUY"), ("polymarket", "BUY")]
    (h,) = v["polymarket"].buys
    assert h.shares == pytest.approx(8.0) and h.order_type == "FAK"         # exactly what Limitless filled
    assert str(h.max_price) == "0.47"                                      # plan 0.44 + 0.03, exactly 2 decimals
    assert h.usd == pytest.approx(8 * 0.44 + 0.01)                         # book shows 30 at 0.44
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["result"] == "hedged" and float(r["held_yes"]) == float(r["held_no"]) == 8


def test_no_limitless_fill_sends_nothing_to_polymarket(tmp_path):
    v = {"polymarket": FakeVenue("polymarket"), "limitless": FakeVenue("limitless", buy_shares=0.0)}
    b = trade_with(tmp_path, v, together=False)
    assert v["polymarket"].buys == [] and b.state["open"] == []
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["result"] == "no_fill" and r["no_status"] == "not_sent"


def test_limitless_unknown_halts_before_polymarket(tmp_path):
    v = {"polymarket": FakeVenue("polymarket"), "limitless": FakeVenue("limitless", unknown=True)}
    b = trade_with(tmp_path, v, together=False)
    assert v["polymarket"].buys == [] and b.blocked() == "halted"


def test_short_hedge_is_sold_back_on_limitless(tmp_path):
    v = {"polymarket": FakeVenue("polymarket", buy_shares=6.0), "limitless": FakeVenue("limitless")}
    b = trade_with(tmp_path, v, together=False)
    (sell,) = v["limitless"].sells                                # Limitless 10, Polymarket 6: sell 4 YES
    assert sell[0] == "L0" and sell[1] == pytest.approx(4.0) and sell[2] == pytest.approx(0.47)   # 0.50 - 0.03
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["result"] == "partial" and float(r["held_yes"]) == float(r["held_no"]) == pytest.approx(6)
    assert len(b.state["open"]) == 1


def test_sell_back_retries_at_wider_prices(tmp_path):
    v = {"polymarket": FakeVenue("polymarket", buy_shares=0.0),
         "limitless": FakeVenue("limitless", sell_seq=[0.0, 3.0, 7.0])}
    b = trade_with(tmp_path, v, together=False)
    sells = v["limitless"].sells
    assert [x[2] for x in sells] == pytest.approx([0.47, 0.44, 0.40])    # 3, 6, 10 cents under 0.50
    assert [x[1] for x in sells] == pytest.approx([10.0, 10.0, 7.0])
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["result"] == "one_leg" and float(r["unwind_shares"]) == pytest.approx(10)
    assert r["unwind_status"] == "ok (3 tries)" and b.state["open"] == []      # fully out: booked at once
    (s,) = read(tmp_path / "dry", "settled")
    gross = 3 * 0.44 + 7 * 0.40 - 10 * 0.50                     # -0.88 before Limitless's fees
    assert float(s["pnl"]) == pytest.approx(-float(r["cost"])) and -1.5 < float(s["pnl"]) < gross


def test_unsold_shares_are_held_after_all_tries(tmp_path):
    v = {"polymarket": FakeVenue("polymarket", buy_shares=0.0), "limitless": FakeVenue("limitless", sell_shares=0.0)}
    b = trade_with(tmp_path, v, together=False)
    assert len(v["limitless"].sells) == 3
    (t,) = b.state["open"]
    assert t["legs"][0][3] == pytest.approx(10)


def test_hedge_below_polymarket_minimum_is_not_sent(tmp_path):
    v = {"polymarket": FakeVenue("polymarket"), "limitless": FakeVenue("limitless", buy_shares=4.0)}
    trade_with(tmp_path, v, together=False)
    assert v["polymarket"].buys == []                             # 4 < Polymarket's 5-share minimum
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["no_status"] == "below_min_size" and float(r["unwind_shares"]) == pytest.approx(4)


def test_extra_below_venue_minimum_is_held_not_sold(tmp_path):
    v = {"polymarket": FakeVenue("polymarket", buy_shares=13.0), "limitless": FakeVenue("limitless")}
    trade_with(tmp_path, v, together=False)
    assert v["polymarket"].sells == []                            # 3 extra shares < Polymarket's 5-share minimum
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["unwind_status"] == "below_min_size_held" and float(r["held_no"]) == 13


def test_price_caps_are_clean_decimals():
    # 0.38 + 0.03 once came out as 0.41000000000000003 and Polymarket refused the order (2026-12-09)
    for plan in [x / 100 for x in range(1, 97)]:
        for slip in (0.01, 0.02, 0.03, 0.05, 0.1):
            cap = botmod._floor_tick(plan + slip + 1e-9, 0.01)
            assert len(str(cap).split(".")[1]) <= 2 and abs(cap - (plan + slip)) < 1e-6
    assert str(botmod._floor_tick(0.50 - 0.03, 0.001)) == "0.47"


def test_together_sends_both_legs_at_plan_prices(tmp_path):
    v = {"polymarket": FakeVenue("polymarket"), "limitless": FakeVenue("limitless")}
    trade_with(tmp_path, v)
    (pl,) = v["polymarket"].buys
    (ll,) = v["limitless"].buys
    assert pl.order_type == "FAK" and str(pl.max_price) == "0.44" and pl.shares == ll.shares == 10
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["result"] == "hedged"


def test_together_polymarket_surplus_is_sold_back_on_polymarket(tmp_path):
    v = {"polymarket": FakeVenue("polymarket"), "limitless": FakeVenue("limitless", buy_shares=0.0)}
    b = trade_with(tmp_path, v)
    (sell,) = v["polymarket"].sells                               # Limitless missed: sell the 10 NO back
    assert sell[0] == "P1" and sell[1] == pytest.approx(10) and sell[2] == pytest.approx(0.41)   # 0.44 - 0.03
    assert v["limitless"].sells == [] and b.state["open"] == []
    (r,) = read(tmp_path / "dry", "attempts")
    assert r["result"] == "one_leg" and float(r["unwind_shares"]) == pytest.approx(10)


def test_together_unknown_fill_halts(tmp_path):
    v = {"polymarket": FakeVenue("polymarket", unknown=True), "limitless": FakeVenue("limitless")}
    b = trade_with(tmp_path, v)
    assert b.blocked() == "halted"


def test_hedge_usd_walks_book_within_cap():
    assert botmod.hedge_usd([(0.40, 3), (0.42, 3), (0.50, 10)], 8, 0.45) == pytest.approx(3 * .40 + 3 * .42 + 2 * .45)
    assert botmod.hedge_usd([], 5, 0.47) == pytest.approx(5 * 0.47)


def test_claims_live_only_once_per_market_and_failures_retry(tmp_path):
    pm = FakeVenue("polymarket", claims=[("0xa", "m-a", 25.33, "CONFIRMED"), ("0xb", "m-b", 4.0, "error Timeout")])
    v = {"polymarket": pm, "limitless": FakeVenue("limitless")}
    logs = []
    b = botmod.Bot(v, live=True, root=tmp_path, log=logs.append)

    async def go():
        b.maybe_claim(force=True)
        await b.claim_task
        b.maybe_claim()                                           # within claim_every_s: no new pass
        assert b.claim_task.done()
        await b.claim()
    asyncio.run(go())
    assert b.claimed == {"0xa"} and pm.claim_calls == 2
    assert sum("claimed $25.33" in x for x in logs) == 1 and sum("m-b" in x for x in logs) == 2
    d = botmod.Bot(v, live=False, root=tmp_path / "d", log=QUIET)
    asyncio.run(asyncio.sleep(0)) or d.maybe_claim(force=True)
    assert d.claim_task is None                                   # dry run never claims


def test_unknown_fill_halts_and_blocks_new_trades(tmp_path):
    v = {"polymarket": FakeVenue("polymarket", unknown=True), "limitless": FakeVenue("limitless")}
    b = trade_with(tmp_path, v)
    assert b.state["halted"] and b.blocked() == "halted"
    assert json.loads((tmp_path / "dry" / "state.json").read_text())["halted"]
    assert botmod.Bot(v, live=False, root=tmp_path, log=QUIET).blocked() == "halted"      # survives a restart
    assert botmod.Bot(v, live=False, root=tmp_path, log=QUIET, clear_halt=True).blocked() is None


def test_limits_block_trades(tmp_path):
    b = botmod.Bot({}, botmod.Limits(max_open=1, max_daily_loss=15), live=False, root=tmp_path, log=QUIET)
    assert b.blocked() is None
    b.state["open"] = [{"id": "x"}]
    assert b.blocked() == "max_open"
    b.state["open"] = []
    b.state["realized_today"] = -15.0
    assert b.blocked() == "daily_loss_stop"
    b.state["day"] = "2000-01-01"                                 # a new day resets the loss stop
    assert b.blocked() is None and b.state["realized_today"] == 0.0


def test_skips_when_cash_short_too_small_or_near_close(tmp_path):
    v = {n: FakeVenue(n) for n in ("polymarket", "limitless")}
    b = trade_with(tmp_path / "a", v, cash={"polymarket": 1.0, "limitless": 50.0})
    assert v["limitless"].buys == [] and b.skips["cash_polymarket"] == 1
    b = trade_with(tmp_path / "b", v, lim_size=3)                 # 3 shares < Polymarket's 5-share minimum
    assert v["limitless"].buys == [] and b.skips["too_small"] == 1
    b = trade_with(tmp_path / "c", v, close_in_s=2)
    assert v["limitless"].buys == [] and b.skips["near_close"] == 1


def test_other_series_ignored(tmp_path):
    v = {n: FakeVenue(n) for n in ("polymarket", "limitless")}
    trade_with(tmp_path, v, series=("btc-15min-price",))
    assert v["limitless"].buys == [] and v["polymarket"].buys == []


def test_stream_without_recording_keeps_no_rows(tmp_path):
    s = stream.Stream(tmp_path, sc=SC, log=None, record=False)
    s.add_members(members())
    books(s)
    assert s.books_sink.buf == [] and s.opps_sink.buf == [] and s.events_sink.buf
    s.pool.shutdown()


# ---------- venue response parsing ----------

def test_polymarket_fill_parsing():
    v = PolymarketVenue(None)
    ok = SimpleNamespace(ok=True, order_id="o1", status="matched", making_amount=4.4, taking_amount=10)
    f = v._fill("BUY", "P1", ok, 0)
    assert (f.shares, f.usd, f.unknown) == (10, 4.4, False)
    f = v._fill("SELL", "P1", SimpleNamespace(ok=True, order_id="o2", status="matched", making_amount=6,
                                              taking_amount=2_040_000), 0)
    assert (f.shares, f.usd) == (6, 2.04)                         # raw 6-decimal amounts are scaled
    f = v._fill("BUY", "P1", SimpleNamespace(ok=False, code="fok_not_filled", message="killed"), 0)
    assert (f.shares, f.status, f.unknown) == (0, "fok_not_filled", False)
    f = v._fill("BUY", "P1", SimpleNamespace(ok=True, order_id="o3", status="delayed", making_amount=0,
                                             taking_amount=0), 0)
    assert f.unknown


def test_limitless_execution_parsing():
    f = Fill("limitless", "BUY", "L0")
    LimitlessVenue._apply(f, {"settlementStatus": "MATCHED", "totalsRaw": {
        "contractsGross": "10000000", "usdGross": "5000000", "usdFee": "125000"}})
    assert (f.status, f.shares, f.usd, f.fee) == ("MATCHED", 10.0, 5.0, 0.125)
    f = Fill("limitless", "BUY", "L0")
    LimitlessVenue._apply(f, SimpleNamespace(settlement_status="FAILED", totals_raw=None))
    assert (f.status, f.shares) == ("FAILED", 0.0)
    f = Fill("limitless", "BUY", "L0")
    LimitlessVenue._apply(f, None)
    assert (f.status, f.shares) == ("UNMATCHED", 0.0)


# ---------- credentials ----------

KEY = "0x" + "ab" * 32


def _env(monkeypatch, **kw):
    for n in sum(credmod.VARS.values(), ()):
        monkeypatch.delenv(n, raising=False)
    for k, x in kw.items():
        monkeypatch.setenv(k, x)


def test_credentials_load_and_never_show(monkeypatch, tmp_path):
    _env(monkeypatch, POLYMARKET_PRIVATE_KEY=KEY, POLYMARKET_WALLET="0x" + "1" * 40, LIMITLESS_PRIVATE_KEY=KEY[2:],
         LIMITLESS_TOKEN_ID="tokid", LIMITLESS_TOKEN_SECRET="c2VjcmV0")
    c = credmod.load_trade_credentials(env_file=tmp_path / "none.env")
    assert c.pm_key.value == KEY and c.lim_key.value == KEY       # 0x added when missing
    text = repr(c) + str(c) + str(c.pm_key) + f"{c.lim_secret}"
    assert "ab" * 32 not in text and "c2VjcmV0" not in text and "tokid" not in text


def test_credentials_errors_name_variables_not_values(monkeypatch, tmp_path):
    _env(monkeypatch, POLYMARKET_PRIVATE_KEY=KEY)
    with pytest.raises(SystemExit) as e:
        credmod.load_trade_credentials(env_file=tmp_path / "none.env")
    msg = str(e.value)
    assert "POLYMARKET_WALLET" in msg and "LIMITLESS_TOKEN_ID" in msg and "ab" * 32 not in msg
    _env(monkeypatch, POLYMARKET_PRIVATE_KEY="not-a-key-secretvalue", POLYMARKET_WALLET="0x" + "1" * 40)
    with pytest.raises(SystemExit) as e:
        credmod.load_trade_credentials(("polymarket",), env_file=tmp_path / "none.env")
    assert "POLYMARKET_PRIVATE_KEY" in str(e.value) and "secretvalue" not in str(e.value)


def test_polymarket_wallet_owner_diagnosis():
    pytest.importorskip("polymarket")
    from eth_account import Account
    from polymarket._internal import wallet as w
    from polymarket._internal.environment import get_environment_config
    from kbt.xvenue.live.check import wallet_owner
    from polymarket.environments import PRODUCTION
    cfg = get_environment_config(PRODUCTION).wallet_derivation
    signer = Account.create().address                              # a throwaway key, never used on any venue
    dep = w.derive_beacon_deposit_wallet_address(signer, cfg)
    for wallet, ok in ((dep, True), (Account.create().address, False)):
        cls = w.classify_account(signer=signer, wallet=wallet, config=cfg)
        ctx = SimpleNamespace(signer=SimpleNamespace(address=signer), wallet=wallet, wallet_type=cls.wallet_type,
                              signer_type=cls.signer_type, environment_config=SimpleNamespace(wallet_derivation=cfg))
        r = wallet_owner(SimpleNamespace(_ctx=ctx))
        assert r["ok"] is ok and r["candidates"]["deposit wallet"] == dep


def test_polymarket_refusal_is_not_unknown():
    pytest.importorskip("polymarket")
    from polymarket.errors import RequestRejectedError
    v = PolymarketVenue(None)
    err = RequestRejectedError("the order signer address has to be the address of the API KEY", status=400)
    f = v._error("BUY", "P1", err, 0)
    assert f.status == "rejected" and not f.unknown
    f = v._error("BUY", "P1", ConnectionError("reset"), 0)
    assert f.unknown


def test_polymarket_sell_waits_for_settlement_and_retries():
    pytest.importorskip("polymarket")
    from polymarket.errors import RequestRejectedError
    from kbt.xvenue.live.venues import Leg

    class Client:
        def __init__(self):
            self.calls, self.waited = [], []

        async def place_market_order(self, **kw):
            self.calls.append(kw)
            if kw["side"] == "BUY":
                return SimpleNamespace(ok=True, order_id="b", status="matched", making_amount=1.01,
                                       taking_amount=6.3125)
            if len([c for c in self.calls if c["side"] == "SELL"]) == 1:      # first sell: not settled yet
                raise RequestRejectedError("not enough balance / allowance: the balance is not enough", status=400)
            return SimpleNamespace(ok=True, order_id="s", status="matched", making_amount=6.31, taking_amount=0.95)

        async def create_market_order(self, **kw):              # buys: signed first, then posted
            return kw

        async def post_order(self, signed):
            return await self.place_market_order(**signed)

        async def wait_for_order_fill_settlement(self, order, timeout_s=30):
            self.waited.append(order.order_id)
            return ("0xtx",)

    v = PolymarketVenue(None)
    v.c = Client()
    v.SELL_RETRY_S = 5

    async def go():
        b = await v.buy(Leg("polymarket", "T", 6.3, 0.17, 1.01))
        s = await v.sell("T", b.shares, 0.11)
        return b, s
    b, s = asyncio.run(go())
    assert v.c.waited == ["b"] and b.shares == 6.3125
    assert b.timing.startswith("prepare ") and ", send " in b.timing
    assert v.c.calls[0]["max_price"] == "0.17" and v.c.calls[0]["order_type"] == "FOK"
    assert (s.status, s.shares, s.usd) == ("matched", 6.31, 0.95)
    assert [c["side"] for c in v.c.calls] == ["BUY", "SELL", "SELL"]


def test_limitless_sell_waits_until_buy_is_mined_and_retries():
    from kbt.xvenue.live.venues import Leg
    v = LimitlessVenue(None)
    v.SELL_RETRY_S = 5
    calls, polls = [], []

    async def order(side, token, shares, price, slug):
        calls.append(side)
        if side == "BUY":
            return Fill("limitless", "BUY", token, 9.888, 0.445, order_id="b1", status="MATCHED")
        if calls.count("SELL") == 1:
            return Fill("limitless", "SELL", token, status="http_400",
                        error="ValidationError: Insufficient conditional token balance for this order.")
        return Fill("limitless", "SELL", token, shares, 0.3, order_id="s1", status="MATCHED")

    class Http:
        async def post(self, path, body):
            polls.append(body)
            st = "MATCHED" if len(polls) == 1 else "MINED"
            return {"results": [{"status": "found", "orderId": "b1", "data": {"execution": {"settlementStatus": st}}}]}

    v._order, v.http = order, Http()

    async def go():
        b = await v.buy(Leg("limitless", "T", 9.888, 0.05, 0.5, "slug"))
        return await v.sell("T", b.shares, 0.02, "slug")
    s = asyncio.run(go())
    assert len(polls) == 2 and calls == ["BUY", "SELL", "SELL"] and s.shares == 9.888 and v.pending == {}


def test_limitless_buy_spends_the_planned_cost():
    from kbt.xvenue.live.venues import Leg
    v = LimitlessVenue(None)
    sent = []

    async def order(side, token, shares, price, slug):
        sent.append((shares, price))
        return Fill("limitless", side, token, status="UNMATCHED")
    v._order = order
    # plan: 10 shares across 0.50 x 6 and 0.52 x 4 = $5.08; the limit is the deeper level 0.52
    asyncio.run(v.buy(Leg("limitless", "T", 10, 0.52, 5.08, "slug")))
    (shares, price), = sent
    assert price == 0.52 and shares * price <= 5.08 + 1e-9 and shares == pytest.approx(9.769, abs=1e-3)


def test_dashboard_summary_and_partial_log(tmp_path):
    from kbt.xvenue.live import dashboard
    from kbt.xvenue.stream import Sink
    root = tmp_path / "live"
    a = Sink(root, "attempts", botmod.ATTEMPT_COLS)
    s = Sink(root, "settled", botmod.SETTLE_COLS)
    t = now_ms()
    for i, res in enumerate(("hedged", "no_fill", "hedged")):
        a.add({"recv_ms": t + i, "decided_ms": t + i, "done_ms": t + i, "trade_id": f"x{i}", "result": res,
               "held_yes": 5, "held_no": 5, "cost": 4.8, "yes_shares": 5, "yes_usd": 2.5, "no_shares": 5, "no_usd": 2.2})
    a.flush()
    s.add({"recv_ms": t + 10, "trade_id": "x0", "pnl": 0.2})
    s.flush()
    (root / "state.json").write_text(json.dumps({"day": "d", "realized_today": 0.2, "halted": None,
                                                 "open": [{"id": "x2"}]}))
    path = next(root.glob("*/attempts.csv.gz"))
    path.write_bytes(path.read_bytes() + b"\x1f\x8b\x08\x00garbage")   # a member the bot is still writing
    out = dashboard.summarize(root)
    assert out["attempts"] == 3 and out["settled"] == 1 and out["realized"] == pytest.approx(0.2)
    assert out["counts"] == {"hedged": 2, "no_fill": 1} and out["open"] == 1
    assert out["locked_open"] == pytest.approx(0.2)                    # x2: 5 shares paid out for $4.80
    by = {x["id"]: x for x in out["trades"]}
    assert (by["x0"]["state"], by["x2"]["state"], by["x1"]["state"]) == ("settled", "open", "closed")


WEBSITE_CLAIM = ("0x01b7037c000000000000000000000000833589fcd6edb6e08f4c7c32d4f71b54bda02913" + "0" * 64
                 + "8e67a52e8aea7823904bdb9b9770415318cf4eb84c20e7513431e320567870e2" + "0" * 62 + "80"
                 + "0" * 63 + "2" + "0" * 63 + "1" + "0" * 63 + "2")


def test_redeem_data_matches_the_websites_claim():
    from kbt.xvenue.live import chain
    # the call part of a real claim sent from the Limitless website (it appends an attribution tag after it)
    assert chain.redeem_data("0x8e67a52e8aea7823904bdb9b9770415318cf4eb84c20e7513431e320567870e2") == WEBSITE_CLAIM


def test_limitless_claim_redeems_only_unclaimed_resolved_winners(monkeypatch):
    from kbt.xvenue import limitless
    from kbt.xvenue.live import chain
    hist = [{"strategy": "Market Buy", "market": {"slug": s}} for s in ("won", "lost", "open", "done", "won")]
    hist.append({"strategy": "Claim", "market": {"slug": "done"}})
    mk = {s: SimpleNamespace(raw={"conditionId": f"0x{s}", "winningOutcomeIndex": None if s == "open" else 1},
                             token_ids=[f"{s}-0", f"{s}-1"]) for s in ("won", "lost", "open", "done")}
    held = {"won-1": 25.33, "lost-1": 0.0}
    sent = []
    monkeypatch.setattr(limitless, "get_market", lambda slug: mk[slug])
    monkeypatch.setattr(chain, "resolved_on_chain", lambda cid: True)
    monkeypatch.setattr(chain, "ctf_balance", lambda owner, tok: held.get(tok, 0.0))
    monkeypatch.setattr(chain, "send_tx", lambda key, to, data: sent.append((to, data)) or ("0xhash", True))
    v = LimitlessVenue(SimpleNamespace(lim_key=SimpleNamespace(value="k")))
    v.account = SimpleNamespace(address="0xme")

    async def hist_get(path):
        return {"data": hist, "nextCursor": None}
    v.http = SimpleNamespace(get=hist_get)
    assert asyncio.run(v.claim(send=False)) == [("0xwon", "won", 25.33, "claimable")] and sent == []
    (r,) = asyncio.run(v.claim())
    assert r[:3] == ("0xwon", "won", 25.33) and r[3].startswith("confirmed")
    assert sent == [(chain.CTF_BASE, chain.redeem_data("0xwon"))]
    assert v.nothing_to_claim == {"lost"}
    assert asyncio.run(v.claim(done={"0xwon"})) == []                 # already claimed this run
