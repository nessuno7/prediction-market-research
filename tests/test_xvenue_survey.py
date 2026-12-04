"""Offline tests for kbt.xvenue.survey: resolver labels, tiers, families and the target list."""
import pandas as pd

from kbt.xvenue import match, survey
from kbt.xvenue.models import Market

T0 = 1796356800000
STREAM = "https://data.chain.link/streams/btc-usd-twap-60s-streams"
RULES = "Up if the Chainlink BTC/USD TWAP is greater than or equal to the price at the beginning."


def pm(**kw):
    d = dict(venue="polymarket", market_id="0xabc", title="Bitcoin Up or Down", slug="btc-updown-15m-1796356800",
             outcomes=["Up", "Down"], open_ts_ms=T0, close_ts_ms=T0 + 900_000, resolution_source=STREAM, rules=RULES,
             raw={"_series": {"slug": "btc-up-or-down-15m", "recurrence": "15m"}, "volume24hr": 1000})
    d.update(kw)
    return Market(**d)


def lim(**kw):
    d = dict(venue="limitless", market_id="btc-up-or-down-15-min-1796356800", title="BTC Up or Down - 15 Min",
             slug="btc-up-or-down-15-min-1796356800", outcomes=["Up", "Down"], open_ts_ms=T0,
             close_ts_ms=T0 + 900_000, resolution_source=STREAM, rules=RULES, series="btc-15min-price",
             raw={"automationType": "lumy", "metadata": {"frequencySubType": "minutes_15"}})
    d.update(kw)
    return Market(**d)


def pair(a, b, method="published_link"):
    rel, flip, checks, issues = match.compare(a, b)
    return match.Pair(a, b, method, rel, flip, checks, issues)


def test_resolver_labels():
    assert survey.resolver(pm()) == "uma (from feed)"
    assert survey.resolver(pm(resolution_source="https://www.nba.com/", rules="NBA game")) == "uma (human proposer)"
    assert survey.resolver(lim()) == "auto (feed)"
    assert survey.resolver(lim(raw={"automationType": "manual"})) == "limitless team"
    assert survey.resolver(lim(raw={"automationType": "sports"})) == "auto (sports data)"
    assert survey.resolver(Market(venue="myriad", market_id="m", title="t", raw={"oracle": {"name": "Myriad"}})) == "myriad team"


def test_tiers():
    assert survey.tier(pair(pm(), lim())) == "A"
    manual = lim(raw={"automationType": "manual"})
    assert survey.tier(pair(pm(), manual)) == "B"
    assert survey.tier(pair(pm(), lim(resolution_source="https://data.chain.link/streams/btc-usd"))) == "C"
    unknown = lim(resolution_source=None, rules="something else entirely", raw={"automationType": "lumy"})
    assert survey.tier(pair(pm(resolution_source=None, rules="x"), unknown)) == "?"


def test_family_prefers_polymarket_series():
    assert survey.family(pair(pm(), lim())) == ("btc-up-or-down-15m", "15m")
    no_series = pm(raw={"_series": {}})
    assert survey.family(pair(no_series, lim())) == ("limitless:btc-15min-price", "minutes_15")
    assert survey.family(pair(no_series, lim(series=None)))[0] == "one-off"


def test_targets_keep_recurring_a_and_b_only():
    rows = [survey.row(pair(pm(), lim())),
            survey.row(pair(pm(), lim(market_id="x2"))),
            survey.row(pair(pm(raw={"_series": {"slug": "fed-annual", "recurrence": "annual"}, "volume24hr": 5}), lim())),
            survey.row(pair(pm(raw={"_series": {}}), lim(series=None))),
            survey.row(pair(pm(raw={"_series": {"slug": "eth-daily", "recurrence": "daily"}}),
                            lim(resolution_source="https://data.chain.link/streams/eth-usd")))]
    tg = survey.targets(pd.DataFrame(rows))
    assert [t["family"] for t in tg] == ["btc-up-or-down-15m"]
    assert tg[0]["tier"] == "A" and tg[0]["pairs_now"] == 2 and tg[0]["venues"] == ["limitless"]
    assert survey.targets(pd.DataFrame()) == []


def test_sports_with_identical_rules_is_a_sports():
    rules = "In the upcoming NBA game on December 10, if the Rockets win, resolves to Rockets. Source: https://www.nba.com/"
    a = Market(venue="polymarket", market_id="a", title="Rockets vs. Clippers", outcomes=["Rockets", "Clippers"],
               open_ts_ms=0, close_ts_ms=T0, rules=rules, resolution_source="https://www.nba.com/",
               raw={"_event_tags": ["sports", "nba"], "_series": {"slug": "nba-2026", "recurrence": "daily"}})
    b = Market(venue="predictfun", market_id="b", title="Rockets vs. Clippers", outcomes=["HOU", "LAC"],
               open_ts_ms=0, close_ts_ms=T0, rules=rules, raw={"_category": {"resolutionProvider": "THREE_PO"}})
    assert survey.tier(pair(a, b)) == "A-sports"
    reworded = Market(venue="limitless", market_id="c", title="Rockets vs. Clippers", outcomes=["Rockets", "Clippers"],
                      open_ts_ms=0, close_ts_ms=T0, rules="Rockets vs Clippers, Dec 10. Winner per nba.com",
                      raw={"automationType": "manual"})
    assert survey.tier(pair(a, reworded)) == "B"
    weather = Market(**{**a.__dict__, "raw": {"_event_tags": ["weather"]}})
    assert survey.tier(pair(weather, b)) == "B"
    tg = survey.targets(pd.DataFrame([survey.row(pair(a, b)), survey.row(pair(pm(), lim()))]))
    assert [t["tier"] for t in tg] == ["A", "A-sports"]
