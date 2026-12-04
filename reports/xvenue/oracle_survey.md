# Oracle survey: same market, same source, across venues

Run 2026-12-04 05:34 UTC with `python -m kbt.xvenue.survey`. Polymarket is the hub: every other venue's market is paired with the Polymarket market it links to (or, for unlinked up/down markets, the same asset and window). Predict.fun: testnet (no PREDICT_FUN_API_KEY): structure only, not real markets.

## Coverage

| venue | open markets | published link or up/down | paired with Polymarket |
|---|---|---|---|
| limitless | 1238 | 679 | 630 |
| myriad | 101 | 87 | 87 |
| predictfun | 4402 | 3298 | 1524 |


## Tiers

- **A**: same source, settled automatically from a feed on both venues.
- **B**: same source or identical rules text, but a person settles it on at least one venue.
- **C**: source, averaging, tie rule, window or outcomes differ.
- **?**: linked, but the source couldn't be confirmed from published data.

| venue | ? | A | B | C |
|---|---|---|---|---|
| limitless | 14 | 29 | 498 | 89 |
| myriad | 73 | 0 | 13 | 1 |
| predictfun | 12 | 1 | 1406 | 105 |


## Sources seen in pairs

| Polymarket source | other venue source | tier | pairs |
|---|---|---|---|
| aviationweather.gov | aviationweather.gov | B | 499 |
| nba.com | nan | B | 351 |
| nan | nan | B | 241 |
| premierleague.com | premierleague.com | B | 220 |
| weather.gov | weather.gov | B | 101 |
| nan | nan | C | 58 |
| weather.gov.hk | weather.gov.hk | B | 46 |
| ligue1.com | nan | B | 41 |
| binance:btcusdt | binance:btcusdt | B | 39 |
| senate.gov | senate.gov | B | 37 |
| binance:ethusdt | binance:ethusdt | B | 37 |
| nan | trends.withgoogle.com | ? | 37 |
| vlr.gg | nan | B | 31 |
| hltv.org | nan | B | 28 |
| nan | nasdaq.com | ? | 25 |
| googl-usd-regularhoursequityprice-streams | googl-usdt-markpriceindex-datalink | C | 25 |
| nvda-usd-regularhoursequityprice-streams | nvda-usdt-markpriceindex-datalink | C | 25 |
| mu-usd-regularhoursequityprice-streams | mu-usdt-markpriceindex-datalink | C | 25 |
| spcx-usd-regularhoursequityprice-streams | spcx-usdt-markpriceindex-datalink | C | 25 |
| dotabuff.com | nan | B | 21 |
| wunderground.com | wunderground.com | B | 17 |
| ufc.com | nan | B | 15 |
| pyth:equity.us.spy | pyth:equity.us.spy | B | 14 |
| pyth:equity.us.ewy | pyth:equity.us.ewy | B | 14 |
| pyth:metal.xau | pyth:metal.xau | B | 14 |
| pyth:metal.xag | pyth:metal.xag | B | 14 |
| pyth | pyth | ? | 12 |
| bls.gov | bls.gov | B | 12 |
| x.com | x.com | B | 12 |
| inecnigeria.org | inecnigeria.org | B | 11 |


## Targets: recurring markets with the same source on two venues

Pairs open right now; the series keep producing new ones. Sorted by tier, then Polymarket 24 h volume.


| family | every | tier | venues | pairs now | source | resolved by (PM / other) | PM vol 24h |
|---|---|---|---|---|---|---|---|
| btc-up-or-down-daily | daily | A | limitless | 1 | btc-usd-twap-60s-streams | uma (from feed) / auto (feed) | 21,736 |
| btc-up-or-down-hourly | hourly | A | limitless | 1 | btc-usd-twap-60s-streams | uma (from feed) / auto (feed) | 7,206 |
| eth-up-or-down-daily | daily | A | limitless | 1 | eth-usd-twap-60s-streams | uma (from feed) / auto (feed) | 4,668 |
| gold-daily-up-or-down | daily | A | limitless | 1 | pyth:metal.xau | uma (from feed) / auto (feed) | 1,998 |
| eth-up-or-down-hourly | hourly | A | limitless | 1 | eth-usd-twap-60s-streams | uma (from feed) / auto (feed) | 1,329 |
| solana-up-or-down-daily | daily | A | limitless | 1 | sol-usd-twap-60s-streams | uma (from feed) / auto (feed) | 1,276 |
| xrp-up-or-down-daily | daily | A | limitless | 1 | xrp-usd-twap-60s-streams | uma (from feed) / auto (feed) | 732 |
| solana-up-or-down-hourly | hourly | A | limitless | 1 | sol-usd-twap-60s-streams | uma (from feed) / auto (feed) | 578 |
| spy-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.spy | uma (from feed) / auto (feed) | 330 |
| xrp-up-or-down-hourly | hourly | A | limitless | 1 | xrp-usd-twap-60s-streams | uma (from feed) / auto (feed) | 298 |
| nvda-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.nvda | uma (from feed) / auto (feed) | 126 |
| dogecoin-up-or-down-daily | daily | A | limitless | 1 | doge-usd-twap-60s-streams | uma (from feed) / auto (feed) | 126 |
| btc-up-or-down-5m | 5m | A | limitless, predictfun | 2 | btc-usd | uma (from feed) / auto (feed) | 98 |
| bnb-up-or-down-hourly | hourly | A | limitless | 1 | bnb-usd-twap-60s-streams | uma (from feed) / auto (feed) | 89 |
| bnb-up-or-down-daily | daily | A | limitless | 1 | bnb-usd-twap-60s-streams | uma (from feed) / auto (feed) | 73 |
| eth-up-or-down-15m | 15m | A | limitless | 1 | eth-usd-twap-60s-streams | uma (from feed) / auto (feed) | 66 |
| btc-up-or-down-15m | 15m | A | limitless | 1 | btc-usd-twap-60s-streams | uma (from feed) / auto (feed) | 35 |
| doge-up-or-down-hourly | hourly | A | limitless | 1 | doge-usd-twap-60s-streams | uma (from feed) / auto (feed) | 6 |
| amzn-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.amzn | uma (from feed) / auto (feed) | 5 |
| aapl-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.aapl | uma (from feed) / auto (feed) | 0 |
| eth-up-or-down-5m | 5m | A | limitless | 1 | eth-usd-twap-60s-streams | uma (from feed) / auto (feed) | 0 |
| googl-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.googl | uma (from feed) / auto (feed) | 0 |
| hood-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.hood | uma (from feed) / auto (feed) | 0 |
| meta-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.meta | uma (from feed) / auto (feed) | 0 |
| msft-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.msft | uma (from feed) / auto (feed) | 0 |
| nflx-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.nflx | uma (from feed) / auto (feed) | 0 |
| pltr-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.pltr | uma (from feed) / auto (feed) | 0 |
| spcx-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.spcx | uma (from feed) / auto (feed) | 0 |
| tsla-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.tsla | uma (from feed) / auto (feed) | 0 |
| nba-2026 | daily | B | limitless, predictfun | 351 | nba.com | uma (human proposer) / three_po | 6,291,758 |
| fomc | monthly | B | limitless | 5 | federalreserve.gov | uma (human proposer) / limitless team | 5,404,986 |
| bitcoin-hit-price-monthly | monthly | B | limitless | 24 | binance:btcusdt | uma (from feed) / limitless team | 4,642,579 |
| counter-strike | daily | B | limitless | 28 | hltv.org | uma (human proposer) / auto (sports data) | 3,533,267 |
| dota-2 | daily | B | limitless, predictfun | 26 | dotabuff.com | uma (human proposer) / auto (sports data) | 2,637,449 |
| bitcoin-hit-price-weekly | weekly | B | limitless | 14 | binance:btcusdt | uma (from feed) / limitless team | 1,281,362 |
| ethereum-hit-price-monthly | monthly | B | limitless | 23 | binance:ethusdt | uma (from feed) / limitless team | 427,146 |
| ufc | weekly | B | limitless | 15 | ufc.com | uma (human proposer) / limitless team | 294,134 |
| valorant | daily | B | limitless | 31 | vlr.gg | uma (human proposer) / auto (sports data) | 276,194 |
| ethereum-hit-price-weekly | weekly | B | limitless | 14 | binance:ethusdt | uma (from feed) / limitless team | 260,322 |
| premier-league-2025 | daily | B | predictfun | 220 | premierleague.com | uma (human proposer) / three_po | 125,723 |
| seoul-daily-weather | daily | B | predictfun | 43 | aviationweather.gov | uma (human proposer) / three_po | 50,501 |
| tokyo-daily-weather | daily | B | predictfun | 54 | aviationweather.gov | uma (human proposer) / three_po | 45,368 |
| nyc-daily-weather | daily | B | predictfun | 43 | aviationweather.gov | uma (human proposer) / three_po | 38,844 |
| hong-kong-daily-weather | daily | B | predictfun | 46 | weather.gov.hk | uma (human proposer) / three_po | 37,168 |
| houston-daily-weather | daily | B | predictfun | 66 | aviationweather.gov | uma (human proposer) / three_po | 27,940 |
| paris-daily-weather | daily | B | predictfun | 59 | aviationweather.gov | uma (human proposer) / three_po | 26,130 |
| shanghai-daily-weather | daily | B | predictfun | 57 | aviationweather.gov | uma (human proposer) / three_po | 25,916 |
| chicago-daily-weather | daily | B | predictfun | 49 | aviationweather.gov | uma (human proposer) / three_po | 20,006 |
| miami-daily-weather | daily | B | predictfun | 58 | aviationweather.gov | uma (human proposer) / three_po | 18,119 |
| taipei-daily-weather | daily | B | predictfun | 60 | aviationweather.gov | uma (human proposer) / three_po | 14,983 |
| shenzhen-daily-weather | daily | B | predictfun | 43 | aviationweather.gov | uma (human proposer) / three_po | 14,087 |
| london-daily-weather | daily | B | predictfun | 37 | aviationweather.gov | uma (human proposer) / three_po | 13,062 |
| spy-hit-price-weekly | weekly | B | limitless | 14 | pyth:equity.us.spy | uma (from feed) / limitless team | 10,019 |
| seattle-daily-weather | daily | B | predictfun | 48 | aviationweather.gov | uma (human proposer) / three_po | 8,863 |
| us-annual-inflation | monthly | B | limitless | 12 | bls.gov | uma (human proposer) / limitless team | 7,529 |
| gold-hit-price-weekly | weekly | B | limitless | 14 | pyth:metal.xau | uma (from feed) / limitless team | 3,518 |
| trump-monthly-meeting | monthly | B | limitless | 5 | None | uma (human proposer) / limitless team | 3,246 |
| atp | daily | B | limitless | 4 | atptour.com | uma (human proposer) / auto (sports data) | 2,528 |
| silver-hit-price-weekly | weekly | B | limitless | 14 | pyth:metal.xag | uma (from feed) / limitless team | 2,303 |
| wta | daily | B | limitless | 8 | wtatennis.com | uma (human proposer) / auto (sports data) | 1,825 |
| how-low-5-year-treasury | monthly | B | limitless | 9 | home.treasury.gov | uma (human proposer) / limitless team | 1,726 |
| bab-el-mandeb-strait-effectively-closed | monthly | B | limitless | 1 | portwatch.imf.org | uma (human proposer) / limitless team | 1,347 |
| ewy-hit-price-weekly | weekly | B | limitless | 14 | pyth:equity.us.ewy | uma (from feed) / limitless team | 65 |
| dxy-hit-price-monthly | monthly | B | limitless | 2 | pyth | uma (from feed) / limitless team | 0 |
| ligue-1-2025 | daily | B | predictfun | 41 | ligue1.com | uma (human proposer) / three_po | 0 |
| soccer-fifwc | daily | B | predictfun | 8 | fifa.com | uma (human proposer) / predict_dot_fun | 0 |


## Linked but different (tier C), examples

| venue | market | issues |
|---|---|---|
| limitless | South Africa vs Bangladesh | end dates differ by 6 days |
| limitless | August 31 | end dates differ by 122 days |
| limitless | October 31 | end dates differ by 61 days |
| limitless | September 30 | end dates differ by 92 days |
| limitless | August 31 | end dates differ by 122 days |
| limitless | September 30 | end dates differ by 92 days |
| limitless | August 31 | end dates differ by 122 days |
| limitless | October 31 | end dates differ by 61 days |
| limitless | September 30 | end dates differ by 92 days |
| limitless | August 31 | end dates differ by 122 days |
| limitless | November 30 | end dates differ by 31 days |
| limitless | October 31 | end dates differ by 61 days |
| limitless | September 30 | end dates differ by 92 days |
| limitless | October 31 | end dates differ by 61 days |
| limitless | September 30 | end dates differ by 92 days |
