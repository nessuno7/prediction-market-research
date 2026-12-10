"""One tiny real round trip on one venue, to prove orders, fills and sells work before the bot goes live.

    python -m kbt.xvenue.live.testtrade --venue polymarket
    python -m kbt.xvenue.live.testtrade --venue limitless

It waits for the current BTC 5-minute market to offer an outcome cheap enough that --shares of it cost at most
--max-usd, shows the order and asks you to type YES, buys it, then sells the same shares straight back
(accepting up to --sell-slip under the buy price). It prints what the venue reported for each order, so the
fill reading can be checked against the venue's website. Worst case loses the purchase price (<= --max-usd).
Polymarket's minimum order is 5 shares.
"""
import argparse
import asyncio
import time

from kbt.xvenue import limitless, polymarket
import math

from kbt.xvenue.live.bot import MIN_SHARES, MIN_USD, TICK, _floor_tick
from kbt.xvenue.live.check import geoblock
from kbt.xvenue.live.creds import load_trade_credentials
from kbt.xvenue.live.venues import LimitlessVenue, Leg, PolymarketVenue

SLUG = {"polymarket": "btc-updown-5m-{t}", "limitless": "btc-up-or-down-5-min-{t}"}
API = {"polymarket": polymarket, "limitless": limitless}


def current_market(venue, min_left_s=45):
    now = int(time.time())
    for t in (now // 300 * 300, now // 300 * 300 + 300):
        try:
            m = API[venue].get_market(SLUG[venue].format(t=t))
        except Exception:
            continue
        if m.close_ts_ms and m.close_ts_ms / 1000 - time.time() >= min_left_s:
            return m
    return None


def cheapest(venue, m):
    """(outcome, best ask, best bid) of the outcome with the lower ask."""
    best = None
    for i in (0, 1):
        b = API[venue].get_book(m, i)
        if b.asks and (best is None or b.asks[0][0] < best[1]):
            best = (i, float(b.asks[0][0]), float(b.bids[0][0]) if b.bids else 0.0)
    return best


def show(tag, f, out):
    out(f"{tag}: status={f.status!r} shares={f.shares:g} usd=${f.usd:.4f} fee=${f.fee:.4f} "
        f"order={f.order_id} in {f.done_ms - f.sent_ms} ms" + (f" error={f.error!r}" if f.error else "")
        + (" OUTCOME UNKNOWN: check the website" if f.unknown else ""))
    out(f"  venue response: {f.raw}")


async def run(a, out=print):
    if a.venue == "polymarket":
        g = geoblock()
        if "error" in g or g.get("blocked") is not False:
            raise SystemExit(f"not trading: Polymarket location check did not pass ({g})")
    v = (PolymarketVenue if a.venue == "polymarket" else LimitlessVenue)(load_trade_credentials((a.venue,)))
    await v.start()
    try:
        if a.venue == "limitless":
            mode = (await v.profile()).get("tradeWalletOption")
            if mode != "eoa":
                raise SystemExit(f"Limitless trading mode is {mode!r}: run python -m kbt.xvenue.live.check --set-eoa")
        base = max(a.shares, MIN_SHARES[a.venue])

        def size(limit):
            """Shares to buy at `limit`: at least --shares and the venue's minimum, and worth at least its
            minimum dollar amount (Polymarket: $1)."""
            need = MIN_USD[a.venue] + 0.01
            return base if base * limit >= need else math.ceil(need / limit * 100) / 100

        deadline = time.time() + a.wait
        shares = base
        while True:
            m = current_market(a.venue)
            c = cheapest(a.venue, m) if m else None
            if c:
                shares = size(min(0.99, c[1] + a.buy_room))
                if shares * min(0.99, c[1] + a.buy_room) <= a.max_usd:
                    break
            if time.time() > deadline:
                raise SystemExit(f"no outcome cheap enough in {a.wait:g} s ({shares:g} shares must cost <= "
                                 f"${a.max_usd:g}; best ask {c[1] if c else None})")
            await asyncio.sleep(3)
        i, ask, bid = c
        limit = round(min(0.99, ask + a.buy_room), 3)
        shares = size(limit)
        out(f"{a.venue} {m.slug}: buy {shares:g} shares of {m.outcomes[i] if m.outcomes else i} at <= {limit} "
            f"(best ask {ask}; at most ${shares * limit:.2f}), then sell them back at >= "
            f"{max(TICK[a.venue], _floor_tick(ask - a.sell_slip, TICK[a.venue])):.3f}. Cash now ${await v.cash():.2f}")
        if not a.yes and input("Type YES to place this real order: ").strip() != "YES":
            raise SystemExit("cancelled")
        buy = await v.buy(Leg(a.venue, m.token_ids[i], shares, limit, shares * limit, m.slug))
        show("BUY ", buy, out)
        if buy.unknown or buy.shares <= 0:
            return
        px = max(TICK[a.venue], _floor_tick((buy.avg_price or ask) - a.sell_slip, TICK[a.venue]))
        sell = await v.sell(m.token_ids[i], buy.shares, round(px, 3), m.slug)
        show("SELL", sell, out)
        out(f"round trip: paid ${buy.usd + buy.fee:.4f}, got back ${sell.usd - sell.fee:.4f}; cash now "
            f"${await v.cash():.2f}")
    finally:
        await v.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--venue", choices=["polymarket", "limitless"], required=True)
    ap.add_argument("--shares", type=float, default=5.0)
    ap.add_argument("--max-usd", type=float, default=1.20,
                    help="most the buy may cost (Polymarket needs at least $1)")
    ap.add_argument("--sell-slip", type=float, default=0.05)
    ap.add_argument("--buy-room", type=float, default=0.0,
                    help="pay up to this much above the best ask (helps the order fill after Limitless's delay)")
    ap.add_argument("--wait", type=float, default=600, help="seconds to wait for a cheap enough outcome")
    ap.add_argument("--yes", action="store_true", help="skip typing YES")
    asyncio.run(run(ap.parse_args(argv)))


if __name__ == "__main__":
    main()
