# Cross-venue arbitrage plan (branch `market-open-arbitrage`)

Last updated 2026-12-08. Phases run in order: a phase starts only when the one before it works.

Goal: find riskless (or near-riskless) gaps between the same market on different prediction-market
venues, with every fee priced in, and later trade them. Edge is expected around market creation and
just before settlement.

## Venues

| Venue | Role | Status |
|---|---|---|
| Polymarket | hub: every pair is matched to its Polymarket market | in use |
| Limitless | tier A crypto, daily stocks/gold, sports | in use |
| Predict.fun | crypto 5m (different oracle), sports | in use (mainnet key in `.env`) |
| Myriad | dropped: few markets, resolved by hand by Myriad's team | not used |
| Kalshi | user cannot trade there | not used |

Whether the user can legally trade on each venue is still to be checked (user, later).

## Groups of pairs

| Group | What | Venues | Data feed | Results |
|---|---|---|---|---|
| **A-crypto** | tier A recurring crypto up/down: BTC, ETH at 5m and 15m; BTC, ETH, SOL, XRP, DOGE, BNB hourly and daily (16 families). Same Chainlink 60 s TWAP stream on both venues | Polymarket, Limitless | WebSocket | normal |
| **risky-crypto** | Predict.fun BTC, ETH, BNB 5m. Predict.fun settles on Chainlink **spot** (BTC/USDT top of book); Polymarket and Limitless on the **60 s TWAP** (BTC/USD). They can settle opposite ways when the price ends very close to the start. The user accepts that risk | Predict.fun vs Polymarket, Predict.fun vs Limitless | WebSocket | kept **separate**, always labeled "risky (different oracle)" |
| **A-other** | tier A daily stock and gold up/down (13 families) | Polymarket, Limitless | REST polling (existing recorder) | normal |
| **sports** | A-sports (identical rules) | Polymarket, Limitless, Predict.fun | on hold until phase 3 | — |

Every opportunity is computed the same way in both crypto groups: buy both sides across two venues
(YES on one, NO on the other), walk the book depth, taker fees on both legs (Polymarket feeSchedule,
Limitless 0.05·p·(1−p), Predict.fun bps·min(p, 1−p); some Predict.fun wallets pay 10 % less).

## Phase 1 — crypto, WebSocket (now)

1. WebSocket recorder for A-crypto and risky-crypto:
   - Polymarket: `wss://ws-subscriptions-clob.polymarket.com/ws/market` (no key). Events `book`
     (full book), `price_change` (one level changed, with new best bid/ask), `best_bid_ask`,
     `last_trade_price` (public trades with size, side, fee rate, tx hash). Timestamps in ms.
   - Limitless: Socket.IO `wss://ws.limitless.exchange`, namespace `/markets` (no key).
     `orderbookUpdate` = full book on every change (coalesced), ISO timestamp, `version` sequence;
     `marketCreated`, `marketResolved`. No public trade stream (REST only). Connection closed by
     the venue after 24 h: open a second one before then.
   - Predict.fun: `wss://ws.predict.fun/ws` (`x-api-key`). `predictOrderbook/{id}` = full book on
     every change, `updateTimestampMs`; `predictTopOfBook`, `predictMarketStatus`. Must echo the
     heartbeat every 15 s. No public trade stream.
   - New 5m/15m/hourly markets are subscribed as soon as they are listed (Limitless
     `marketCreated`; Polymarket/Predict.fun by slug and series schedule).
2. Storage: what to keep is to be agreed with the user (see open questions).
3. Keep the REST recorder for A-other (daily stocks/gold) only.
4. EDA on the new data: gaps after fees, how long they last, size available, time since open and
   time to close, A-crypto and risky-crypto reported separately.
5. Then paper trading: simulate fills on the live books (with Limitless' 250–500 ms taker delay)
   before any real order. Live orders only after the user confirms venues are legal and funds them;
   the user starts live trading, keys are loaded only through `load_credentials()`.

"Phase 1 works" = to be defined with the user (see open questions).

## Phase 2 — crypto across durations (after phase 1 works)

5m, 15m, hourly and daily markets overlap in time: every hour ends at the same moment as a 15m and a
5m market. When two markets on the same feed **end together**, their outcomes are tied:
if the price at the start of the shorter market S is at or above the longer market's start price L,
then the longer one is at least as likely to finish Up. Buying "longer Up" + "shorter Down" then
pays at least $1 whatever happens (both win if the price ends between L and S), so a combined cost
under $1 after fees is a riskless gap; the mirror trade applies when S < L. Markets that only
**start** together carry no such guarantee. Only pairs on the same oracle (Polymarket and Limitless
TWAP) qualify; Predict.fun spot pairs would go in the risky group.

## Phase 3 — sports (after the whole crypto strategy works)

1. Find exactly when each game market opens on Predict.fun and on Polymarket (and the lag between
   them), so the code can start watching a game the moment it is listed — where most of the edge
   is likely to be. The recorder already stores both venues' `createdAt` per pair.
2. Pick the sport or league with the most volume (big names: Champions League, NFL, ...) and focus
   there.

## Findings so far (for reference)

- Dec 6–8, Polymarket vs Limitless, REST polling: 0.07 % of polls positive after fees; about $4.59
  over 38 h after removing timing artifacts, roughly 1 share per hit, gone by the next 5 s poll.
  Sports: no real gaps. Most hits came in the last minutes of 5m BTC markets.
- Predict.fun mainnet fees: 54 % of fills at the formula, 46 % exactly 10 % less.
- Predict.fun has no tier A crypto (different oracle); its 2,700+ sports pairs are A-sports.

## Open questions

See the conversation of 2026-12-08: storage, definition of "phase 1 works", phase 2 and 3 details.
