# Final report: cross-venue arbitrage and BTC prediction-market strategies

Branch `market-open-arbitrage`, 2026-12-03 to 2026-12-22. Closed: every approach tested was break-even or
worse after costs. The work and tools are kept here; new work continues on a new branch.

## Verdict

**Polymarket's crypto Up/Down markets are efficient at every speed we can reach.** Over three weeks we tested:
- arbitrage between venues, by chasing gaps and by resting orders;
- arbitrage inside Polymarket's strike ladders;
- three directional models: dip-buying, volatility regimes with z-scores, and fair value from BTC's price.

None made money once fees, slippage and realistic timing were included. Every gap or signal that looked
real turned out to be either too small, too short-lived (gone in under 0.5 s) or a sign of being too slow:
a trade fills exactly when the market is about to move against it.

The live bot made **+$19.56** over 9 settled trades, but **no trade was ever fully hedged**. The profit
came from one-sided positions that happened to win, not from arbitrage.

## 1. Survey: which markets are really the same on two venues (Dec 3–4)

- Clients for markets, trades, books and fees on Polymarket, Limitless, Predict.fun and Myriad (`kbt/xvenue/`).
  **Kalshi was dropped:** the user can't trade this strategy there.
- Matched 2,175 markets to Polymarket from links the venues publish, and sorted them by how they resolve
  (`reports/xvenue/oracle_survey.md`):
  - **A:** same feed, settled automatically;
  - **A-sports:** sports results with word-for-word identical rules;
  - **B and C:** a person settles them, or their sources or rules differ.
- **What was tradable:** only about 30 tier A pairs, all recurring crypto Up/Down markets on Polymarket and
  Limitless (same Chainlink 60 s average). Predict.fun's crypto settles on a different price (spot), so its
  pairs were kept as "risky". **Myriad was dropped:** few markets, settled by hand.

## 2. Recording and paper trading (Dec 4–9)

- **REST polling (Dec 6–8, Polymarket vs Limitless):** 0.07 % of polls showed a gap after fees, about $4.59
  over 38 h, roughly 1 share per hit, gone by the next 5 s poll. Sports pairs: no real gaps.
- **WebSocket recorder** (`kbt/xvenue/stream.py`): full books on both venues at millisecond resolution for
  BTC/ETH 5m/15m, with paper trading built in.
- **Paper results, about 20 h:** counting only gaps a bot reacting in 0.5 s could still catch (≥ 1¢ per
  share after fees, ≥ 5 shares):

  | Cap per trade | Trades | Paper profit |
  |---|---|---|
  | $10 | 122 | $49 |
  | $25 | 125 | $112 |
  | $50 | 125 | $210 |

- **But gaps don't last:** only 51 % of tradable gaps were still there after 0.5 s, 33 % after 1 s and 20 %
  after 2 s.
- **Predict.fun fees** on mainnet: 54 % of fills paid the formula, 46 % exactly 10 % less.

## 3. Live trading, Polymarket × Limitless BTC 5m/15m (Dec 9)

Bot: `kbt/xvenue/live/bot.py`, run by the user with $10–25 per trade and a $10 daily loss stop. Around it:
- balance check;
- automatic claiming on both venues (on-chain for Limitless, gasless for Polymarket), tested on a real
  $26.06 payout;
- a read-only dashboard (`kbt/xvenue/live/dashboard.py`).

Three ways of placing the two orders were tried:

| Order flow | What happened |
|---|---|
| Both at once (first version) | Limitless filled after its 250–500 ms hold. Polymarket's fill-or-kill had already missed |
| Limitless first, then a Polymarket hedge | 4 of 4 Limitless fills: Polymarket had moved past the price cap by the time the hedge arrived (0.37 s after the Limitless fill, once pre-loading cut it from 3.6 s) |
| Both at once, Polymarket fill-what-you-can (final) | Polymarket answered in 0.4–1.0 s, Limitless in about 1.0–1.3 s. Usually only one side filled; the other found no orders at our price |

Bugs found and fixed live:
- a float price (0.41000000000000003) that Polymarket rejected;
- the first order in each market cost 0.6 s while Polymarket's library fetched market details;
- Limitless winnings do not pay out by themselves.

**Live result:** 9 settled trades:

| P&L | +$10.25 | +$11.02 | −$7.59 | −$2.72 | −$1.21 | +$3.22 | $0.00 | +$9.96 | −$3.37 |
|---|---|---|---|---|---|---|---|---|---|

That's **+$19.56** in total, every trade one-sided or partly sold back. Sell-backs on Limitless almost never
found a buyer.

**Why it can't work:** Limitless's hold is designed to stop exactly this. When a Limitless order fills, it's
usually because BTC moved during the hold, and the same move has already shifted Polymarket's price. So a
Limitless fill comes precisely when the hedge will fail.

## 4. Resting orders on Limitless (Dec 9–10)

Idea: rest a bid on Limitless, which avoids the hold and the taker fee, and hedge on Polymarket when it
fills. Replayed on 12 h of recordings (8.7 h with trades) with Limitless's public trade history
(`kbt/xvenue/maker_study.py`).

| Margin kept | Hedge 0.3 s after the fill | 0.5 s | 1 s |
|---|---|---|---|
| 1¢ | +$0.25 | −$4.96 | −$9.08 |
| 2¢ | +$3.46 | −$1.75 | −$5.87 |
| 3¢ | +$5.26 | −$0.35 | −$4.74 |
| 5–20¢ under break-even | 2–6 fills, +$0.75 to +$1.78 | −$3.59 to −$4.76 | about −$7.5 |

Realistic hedge speed is 0.5 s or more, and there every setting loses. Bids get filled just before
Polymarket moves 17–37¢ against the hedge. Limitless also trades very little: $365 of taker volume in
8.7 h on all BTC markets combined.

## 5. Polymarket strike ladders (Dec 18–19)

"Bitcoin above ___" and "Bitcoin price on ___" settle on the same Binance candle, so their prices must fit
together. A read-only scanner (`kbt/xvenue/ladders.py`) checked every combination with a guaranteed payout,
every 5 s, across 9–10 dates and about 194 markets. **In 1.7 h:** 34 cases worth **$0.58 in total**, all at a
strike boundary where an exact price would make them pay less. Nothing tradable.

## 6. Directional models on BTC Up/Down 1h and 4h (Dec 18–22)

Polymarket keeps 1-minute price history for only about a week: 175 one-hour and 44 four-hour markets. Each
study uses fees, 1¢ of slippage each way, and settings chosen on the first half of the week and tested once
on the second.

**Dip-buying** (`kbt/xvenue/dip_study.py`). Buy at 40/35/30 %, then sell at 50–80 % or hold; also a z-score
rule. **All variants lost.** For example, buying at 40 % and selling at 60 %: −4.5¢ a share (1h), −11.8¢
(4h). A side at 35–40 % tends to keep falling: these markets trend rather than swing back.

**Volatility regimes × z-score** (`kbt/xvenue/vol_study.py`). Minutes split by BTC volatility over the past
24 h or 60 min (Binance 1-minute candles):
- In high volatility, dips kept falling rather than bouncing.
- The best rule on the first half (buy the dip at |z| ≥ 2.5 in high volatility, +3.7 to +6.1¢) made
  **+0.4 to +0.8¢ on the second half** (t-stat 0.1–0.2), which is break-even.
- Low and medium volatility had too few trades in the second half to test.

**Fair value** (`kbt/xvenue/fair_value.py`). P(Up) = N(ln(S/S0) / (kσ√t)), with BTC from Binance. The
Binance prices reproduce 213 of 219 official results.
- **Polymarket's price is better calibrated than the model:** Brier score 0.130 vs 0.135. Blending the two
  is worse than the market alone.
- **With BTC data 1 minute old:** the best rule **lost 8.5¢ a trade** on the second half.
- **With fresh BTC data:** +5.5¢ a trade, t-stat 1.05, within noise.
- One minute of delay flips the sign, so the only possible edge is speed, against market makers who reprice
  in under a second.

## Lessons

1. **Assume the price is right until fresh data says otherwise.** Every in-sample edge (paper arbitrage,
   first-half rules) shrank or reversed out of sample or live.
2. **Speed decides everything in crypto markets, and we are slow.** Professional market makers reprice
   within 0.5 s of a BTC move. A home PC with REST orders at 0.4–1 s, plus Limitless's 1 s hold, loses
   that race every time.
3. **A gap you can see is usually one you can't fill.** Fills arrive exactly when the market moves against
   you.
4. **Test with honest timing.** Look-ahead of even one minute turns a losing rule into a winning one.

## What's kept

| Tool | Command |
|---|---|
| WebSocket recorder + paper trading | `python -m kbt.xvenue.stream` |
| Live bot, Polymarket × Limitless (user-run, capped) | `python -m kbt.xvenue.live.bot` |
| Claim winnings on both venues | `python -m kbt.xvenue.live.claim [--list]` |
| Dashboard | `python -m kbt.xvenue.live.dashboard` |
| Resting-order study | `python -m kbt.xvenue.maker_study --hours 12` |
| Ladder scanner and report | `python -m kbt.xvenue.ladders [--report]` |
| Dip, volatility and fair-value studies | `python -m kbt.xvenue.dip_study`, `vol_study`, `fair_value` |

The venue clients, order placement, claiming and recorder can be reused by the next branch (sports).

Open issue on 2026-12-21: Polymarket was unreachable from the user's network. Both of its addresses
presented a certificate that isn't Polymarket's, so something on the network is intercepting the traffic.
Nothing that talks to Polymarket can run until that's resolved.
