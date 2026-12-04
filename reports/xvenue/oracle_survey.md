# Oracle survey: same market, same source, across venues

Run 2026-12-04 05:55 UTC with `python -m kbt.xvenue.survey`. Polymarket is the hub: every other venue's market is paired with the Polymarket market it links to (or, for unlinked up/down markets, the same asset and window). Predict.fun: testnet (no PREDICT_FUN_API_KEY): structure only, not real markets.

## Coverage

| venue | open markets | published link or up/down | paired with Polymarket |
|---|---|---|---|
| limitless | 1237 | 678 | 629 |
| myriad | 101 | 87 | 87 |
| predictfun | 4335 | 3231 | 1459 |


## Tiers

- **A**: same source, settled automatically from a feed on both venues.
- **A-sports**: a sports/esports result with word-for-word identical rules on both venues; only a resolver error remains.
- **B**: same source, but the rules are worded differently or the outcome needs judgment, and a person settles it on at least one venue.
- **C**: source, averaging, tie rule, window or outcomes differ.
- **?**: linked, but the source couldn't be confirmed from published data.

| venue | ? | A | A-sports | B | C |
|---|---|---|---|---|---|
| limitless | 14 | 29 | 49 | 448 | 89 |
| myriad | 73 | 0 | 0 | 13 | 1 |
| predictfun | 12 | 1 | 588 | 753 | 105 |


## Sources seen in pairs

| Polymarket source | other venue source | tier | pairs |
|---|---|---|---|
| aviationweather.gov | aviationweather.gov | B | 499 |
| nba.com | nan | A-sports | 285 |
| premierleague.com | premierleague.com | A-sports | 220 |
| nan | nan | B | 187 |
| weather.gov | weather.gov | B | 101 |
| nan | nan | C | 58 |
| nan | nan | A-sports | 54 |
| weather.gov.hk | weather.gov.hk | B | 46 |
| ligue1.com | nan | A-sports | 41 |
| binance:btcusdt | binance:btcusdt | B | 39 |
| binance:ethusdt | binance:ethusdt | B | 37 |
| nan | trends.withgoogle.com | ? | 37 |
| senate.gov | senate.gov | B | 37 |
| vlr.gg | nan | B | 31 |
| hltv.org | nan | B | 28 |
| mu-usd-regularhoursequityprice-streams | mu-usdt-markpriceindex-datalink | C | 25 |
| nvda-usd-regularhoursequityprice-streams | nvda-usdt-markpriceindex-datalink | C | 25 |
| nan | nasdaq.com | ? | 25 |
| spcx-usd-regularhoursequityprice-streams | spcx-usdt-markpriceindex-datalink | C | 25 |
| googl-usd-regularhoursequityprice-streams | googl-usdt-markpriceindex-datalink | C | 25 |
| dotabuff.com | nan | B | 18 |
| wunderground.com | wunderground.com | B | 17 |
| ufc.com | nan | A-sports | 15 |
| pyth:metal.xau | pyth:metal.xau | B | 14 |
| pyth:metal.xag | pyth:metal.xag | B | 14 |
| pyth:equity.us.ewy | pyth:equity.us.ewy | B | 14 |
| pyth:equity.us.spy | pyth:equity.us.spy | B | 14 |
| pyth | pyth | ? | 12 |
| bls.gov | bls.gov | B | 12 |
| x.com | x.com | B | 12 |


## Targets: recurring markets with the same source on two venues

Pairs open right now; the series keep producing new ones. Sorted by tier, then Polymarket 24 h volume.


| family | every | tier | venues | pairs now | source | resolved by (PM / other) | PM vol 24h |
|---|---|---|---|---|---|---|---|
| btc-up-or-down-hourly | hourly | A | limitless | 1 | btc-usd-twap-60s-streams | uma (from feed) / auto (feed) | 25,185 |
| btc-up-or-down-daily | daily | A | limitless | 1 | btc-usd-twap-60s-streams | uma (from feed) / auto (feed) | 22,334 |
| btc-up-or-down-15m | 15m | A | limitless | 1 | btc-usd-twap-60s-streams | uma (from feed) / auto (feed) | 9,439 |
| eth-up-or-down-daily | daily | A | limitless | 1 | eth-usd-twap-60s-streams | uma (from feed) / auto (feed) | 5,102 |
| eth-up-or-down-hourly | hourly | A | limitless | 1 | eth-usd-twap-60s-streams | uma (from feed) / auto (feed) | 2,955 |
| gold-daily-up-or-down | daily | A | limitless | 1 | pyth:metal.xau | uma (from feed) / auto (feed) | 2,198 |
| solana-up-or-down-daily | daily | A | limitless | 1 | sol-usd-twap-60s-streams | uma (from feed) / auto (feed) | 1,349 |
| spy-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.spy | uma (from feed) / auto (feed) | 1,268 |
| solana-up-or-down-hourly | hourly | A | limitless | 1 | sol-usd-twap-60s-streams | uma (from feed) / auto (feed) | 902 |
| xrp-up-or-down-daily | daily | A | limitless | 1 | xrp-usd-twap-60s-streams | uma (from feed) / auto (feed) | 732 |
| xrp-up-or-down-hourly | hourly | A | limitless | 1 | xrp-usd-twap-60s-streams | uma (from feed) / auto (feed) | 584 |
| bnb-up-or-down-hourly | hourly | A | limitless | 1 | bnb-usd-twap-60s-streams | uma (from feed) / auto (feed) | 143 |
| nvda-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.nvda | uma (from feed) / auto (feed) | 126 |
| dogecoin-up-or-down-daily | daily | A | limitless | 1 | doge-usd-twap-60s-streams | uma (from feed) / auto (feed) | 126 |
| btc-up-or-down-5m | 5m | A | limitless, predictfun | 2 | btc-usd | uma (from feed) / auto (feed) | 88 |
| bnb-up-or-down-daily | daily | A | limitless | 1 | bnb-usd-twap-60s-streams | uma (from feed) / auto (feed) | 73 |
| tsla-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.tsla | uma (from feed) / auto (feed) | 34 |
| eth-up-or-down-5m | 5m | A | limitless | 1 | eth-usd-twap-60s-streams | uma (from feed) / auto (feed) | 25 |
| doge-up-or-down-hourly | hourly | A | limitless | 1 | doge-usd-twap-60s-streams | uma (from feed) / auto (feed) | 14 |
| amzn-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.amzn | uma (from feed) / auto (feed) | 5 |
| aapl-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.aapl | uma (from feed) / auto (feed) | 0 |
| eth-up-or-down-15m | 15m | A | limitless | 1 | eth-usd-twap-60s-streams | uma (from feed) / auto (feed) | 0 |
| googl-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.googl | uma (from feed) / auto (feed) | 0 |
| hood-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.hood | uma (from feed) / auto (feed) | 0 |
| meta-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.meta | uma (from feed) / auto (feed) | 0 |
| msft-daily-up-down | daily | A | limitless | 1 | pyth:equity.us.msft | uma (from feed) / auto (feed) | 0 |
| nflx-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.nflx | uma (from feed) / auto (feed) | 0 |
| pltr-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.pltr | uma (from feed) / auto (feed) | 0 |
| spcx-daily-up-or-down | daily | A | limitless | 1 | pyth:equity.us.spcx | uma (from feed) / auto (feed) | 0 |
| dota-2 | daily | A-sports | limitless, predictfun | 26 | dotabuff.com | uma (human proposer) / auto (sports data) | 2,636,824 |
| ufc | weekly | A-sports | limitless | 15 | ufc.com | uma (human proposer) / limitless team | 294,050 |
| premier-league-2025 | daily | A-sports | predictfun | 220 | premierleague.com | uma (human proposer) / three_po | 125,735 |
| nba-2026 | daily | A-sports | limitless, predictfun | 285 | nba.com | uma (human proposer) / three_po | 107,625 |
| ligue-1-2025 | daily | A-sports | predictfun | 41 | ligue1.com | uma (human proposer) / three_po | 0 |
| soccer-fifwc | daily | A-sports | predictfun | 8 | fifa.com | uma (human proposer) / predict_dot_fun | 0 |
| fomc | monthly | B | limitless | 5 | federalreserve.gov | uma (human proposer) / limitless team | 5,402,428 |
| bitcoin-hit-price-monthly | monthly | B | limitless | 24 | binance:btcusdt | uma (from feed) / limitless team | 4,594,113 |
| counter-strike | daily | B | limitless | 28 | hltv.org | uma (human proposer) / auto (sports data) | 4,588,691 |
| bitcoin-hit-price-weekly | weekly | B | limitless | 14 | binance:btcusdt | uma (from feed) / limitless team | 1,251,127 |
| ethereum-hit-price-monthly | monthly | B | limitless | 23 | binance:ethusdt | uma (from feed) / limitless team | 423,201 |
| valorant | daily | B | limitless | 31 | vlr.gg | uma (human proposer) / auto (sports data) | 346,507 |
| ethereum-hit-price-weekly | weekly | B | limitless | 14 | binance:ethusdt | uma (from feed) / limitless team | 229,771 |
| seoul-daily-weather | daily | B | predictfun | 43 | aviationweather.gov | uma (human proposer) / three_po | 51,187 |
| tokyo-daily-weather | daily | B | predictfun | 54 | aviationweather.gov | uma (human proposer) / three_po | 45,898 |
| hong-kong-daily-weather | daily | B | predictfun | 46 | weather.gov.hk | uma (human proposer) / three_po | 39,048 |
| nyc-daily-weather | daily | B | predictfun | 43 | aviationweather.gov | uma (human proposer) / three_po | 38,444 |
| houston-daily-weather | daily | B | predictfun | 66 | aviationweather.gov | uma (human proposer) / three_po | 27,949 |
| shanghai-daily-weather | daily | B | predictfun | 57 | aviationweather.gov | uma (human proposer) / three_po | 27,897 |
| paris-daily-weather | daily | B | predictfun | 59 | aviationweather.gov | uma (human proposer) / three_po | 26,472 |
| chicago-daily-weather | daily | B | predictfun | 49 | aviationweather.gov | uma (human proposer) / three_po | 19,932 |
| miami-daily-weather | daily | B | predictfun | 58 | aviationweather.gov | uma (human proposer) / three_po | 18,289 |
| taipei-daily-weather | daily | B | predictfun | 60 | aviationweather.gov | uma (human proposer) / three_po | 15,612 |
| shenzhen-daily-weather | daily | B | predictfun | 43 | aviationweather.gov | uma (human proposer) / three_po | 14,365 |
| london-daily-weather | daily | B | predictfun | 37 | aviationweather.gov | uma (human proposer) / three_po | 13,634 |
| spy-hit-price-weekly | weekly | B | limitless | 14 | pyth:equity.us.spy | uma (from feed) / limitless team | 9,968 |
| seattle-daily-weather | daily | B | predictfun | 48 | aviationweather.gov | uma (human proposer) / three_po | 8,874 |
| us-annual-inflation | monthly | B | limitless | 12 | bls.gov | uma (human proposer) / limitless team | 7,529 |
| trump-monthly-meeting | monthly | B | limitless | 5 | None | uma (human proposer) / limitless team | 4,150 |
| gold-hit-price-weekly | weekly | B | limitless | 14 | pyth:metal.xau | uma (from feed) / limitless team | 3,325 |
| silver-hit-price-weekly | weekly | B | limitless | 14 | pyth:metal.xag | uma (from feed) / limitless team | 2,659 |
| atp | daily | B | limitless | 4 | atptour.com | uma (human proposer) / auto (sports data) | 2,539 |
| wta | daily | B | limitless | 8 | wtatennis.com | uma (human proposer) / auto (sports data) | 1,872 |
| how-low-5-year-treasury | monthly | B | limitless | 9 | home.treasury.gov | uma (human proposer) / limitless team | 1,726 |
| bab-el-mandeb-strait-effectively-closed | monthly | B | limitless | 1 | portwatch.imf.org | uma (human proposer) / limitless team | 1,347 |
| ewy-hit-price-weekly | weekly | B | limitless | 14 | pyth:equity.us.ewy | uma (from feed) / limitless team | 155 |
| dxy-hit-price-monthly | monthly | B | limitless | 2 | pyth | uma (from feed) / limitless team | 0 |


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
