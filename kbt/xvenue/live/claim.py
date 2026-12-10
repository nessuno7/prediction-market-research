"""Claim resolved winnings now, without the website. Places no orders.

    python -m kbt.xvenue.live.claim            # list what can be claimed, then claim it
    python -m kbt.xvenue.live.claim --list     # only list

Polymarket: redeems every resolved position that pays something (gas-free for this account type). Limitless
pays resolved positions out on its own, so this only lists any Limitless positions still open.
"""
import argparse
import asyncio

from kbt.xvenue.live.creds import load_trade_credentials
from kbt.xvenue.live.venues import LimitlessVenue, PolymarketVenue


async def run(list_only=False, out=print):
    creds = load_trade_credentials()
    pm, lm = PolymarketVenue(creds), LimitlessVenue(creds)
    await pm.start()
    await lm.start()
    try:
        page = await pm.c.list_positions(user=creds.pm_wallet, status="REDEEMABLE", page_size=100).first_page()
        wins = [p for p in page.items if float(p.current_value or 0) > 0]
        out(f"Polymarket: {len(wins)} resolved position(s) to claim, "
            f"${sum(float(p.current_value) for p in wins):.2f}")
        for p in wins:
            out(f"  {p.slug} {p.outcome}: {float(p.current_size):g} shares, ${float(p.current_value):.2f}")
        pos = await lm.http.get("/portfolio/positions")
        out(f"Limitless: {len(pos.get('clob') or [])} position(s) still open (resolved ones are paid out automatically)")
        if list_only or not wins:
            return
        for cid, slug, usd, outcome in await pm.claim():
            out(f"  claimed ${usd:.2f} from {slug}: {outcome}")
        out(f"Polymarket cash now ${await pm.cash():.2f}")
    finally:
        await pm.close()
        await lm.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--list", action="store_true", help="only list, claim nothing")
    a = ap.parse_args(argv)
    asyncio.run(run(a.list))


if __name__ == "__main__":
    main()
