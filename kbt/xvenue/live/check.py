"""Balance and connection check for live trading. Reads only: places no orders, sends no transactions.

    python -m kbt.xvenue.live.check

Shows, per venue, whether the credentials work, where the money is, which one-time setup steps are still
missing, and the location check. Prints no key or secret.
"""
import argparse
import asyncio
import time

import requests

from kbt.xvenue.live import chain
from kbt.xvenue.live.creds import load_trade_credentials

GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
BTC_SLUGS = {"btc-5min-price": ("btc-up-or-down-5-min-{t}", 300), "btc-15min-price": ("btc-up-or-down-15-min-{t}", 900)}


def geoblock():
    """Polymarket's location check: {"blocked": bool, "country": ..., "region": ...} (None on failure)."""
    try:
        r = requests.get(GEOBLOCK_URL, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def _ok(flag):
    return "OK " if flag else "-- "


def wallet_owner(c):
    """Public addresses only: the key's address, the given wallet, and the wallets this key would own."""
    from polymarket._internal import wallet as w
    ctx = c._ctx
    signer = ctx.signer.address
    cfg_ = ctx.environment_config.wallet_derivation
    cands = {}
    for name, fn in (("deposit wallet", w.derive_beacon_deposit_wallet_address),
                     ("deposit wallet (old)", w.derive_uups_deposit_wallet_address),
                     ("proxy (email login)", w.derive_proxy_wallet_address),
                     ("safe (browser wallet)", w.derive_safe_wallet_address)):
        try:
            cands[name] = fn(signer, cfg_)
        except Exception as e:
            cands[name] = f"? ({type(e).__name__})"
    return {"signer": signer, "wallet": str(ctx.wallet), "wallet_type": ctx.wallet_type,
            "signer_type": getattr(ctx, "signer_type", "?"), "candidates": cands,
            "ok": getattr(ctx, "signer_type", "OWNER") == "OWNER"}


async def check_polymarket(creds, out):
    from kbt.xvenue.live.venues import PolymarketVenue
    out("\nPOLYMARKET")
    v = PolymarketVenue(creds)
    try:
        await v.start()
    except Exception as e:
        out(f"  -- could not connect / authenticate: {type(e).__name__}: {str(e)[:200]}")
        return False
    good = True
    try:
        c = v.c
        owner = wallet_owner(c)
        good &= owner["ok"]
        out(f"  {_ok(owner['ok'])} key address {owner['signer']}; POLYMARKET_WALLET {owner['wallet']} -> "
            f"{owner['wallet_type']} ({owner['signer_type']})")
        if not owner["ok"]:
            out("      POLYMARKET_WALLET is not an account wallet of this key. Wallets this key would own:")
            for k, a in owner["candidates"].items():
                out(f"        {k:<22} {a}")
            out("      Put the one your polymarket.com profile shows in POLYMARKET_WALLET. If none matches, the key")
            out("      in POLYMARKET_PRIVATE_KEY is not the one that controls the Polymarket account.")
        cash = await v.cash()
        good &= cash > 1
        out(f"  {_ok(cash > 1)} trading balance (pUSD): ${cash:,.2f}")
        closed = await v.closed_only()
        good &= not closed
        out(f"  {_ok(not closed)} closed-only mode: {closed}  (True = this account may only close positions)")
        try:
            st = await c.get_trading_approvals_state()
            ready = all(bool(x) for x in st.model_dump().values() if isinstance(x, bool)) if hasattr(st, "model_dump") else None
            out(f"  {_ok(ready)} trading approvals: {st}")
        except Exception as e:
            out(f"  ?   trading approvals: could not read ({type(e).__name__})")
    finally:
        await v.close()
    return good


async def check_limitless(creds, out):
    from kbt.xvenue import limitless
    from kbt.xvenue.live.venues import LimitlessVenue
    out("\nLIMITLESS")
    v = LimitlessVenue(creds)
    good = True
    try:
        await v.start()
        prof = await v.profile()
    except Exception as e:
        out(f"  -- could not authenticate with the API token: {type(e).__name__}: {str(e)[:200]}")
        return False
    try:
        me = v.address
        acct = prof.get("account")
        mode = prof.get("tradeWalletOption")
        smart = prof.get("smartWallet")
        out(f"  OK  API token works; profile id {prof.get('id')}, account {acct}")
        same = bool(acct) and acct.lower() == me.lower()
        good &= same
        out(f"  {_ok(same)} LIMITLESS_PRIVATE_KEY is the account's wallet ({me})"
            + ("" if same else "  <- key belongs to a different address than the Limitless account"))
        eoa = mode == "eoa"
        good &= eoa
        out(f"  {_ok(eoa)} trading mode: {mode}  (orders signed from code need 'eoa')")
        cash_eoa = await asyncio.to_thread(chain.usdc_balance, me)
        out(f"  {_ok(cash_eoa > 1)} USDC at your wallet {me} on Base: ${cash_eoa:,.2f}  (what the bot trades with)")
        good &= cash_eoa > 1
        if smart:
            cash_sw = await asyncio.to_thread(chain.usdc_balance, smart)
            out(f"      USDC in the Limitless smart wallet {smart}: ${cash_sw:,.2f}"
                + ("  <- website deposits land here; withdraw them to your wallet above for EOA trading"
                   if cash_sw > 0.5 else ""))
        eth = await asyncio.to_thread(chain.eth_balance, me)
        out(f"  {_ok(eth > 0.00002)} ETH on Base for approval gas: {eth:.6f}")
        # one-time approvals, read for a live BTC market's contracts
        now = int(time.time())
        for series, (fmt, length) in BTC_SLUGS.items():
            slug = fmt.format(t=now // length * length)
            try:
                m = limitless.get_market(slug)
            except Exception:
                out(f"      {series}: current market {slug} not found")
                continue
            venue = m.raw.get("venue") or {}
            ex, fm = venue.get("exchange"), venue.get("feeModule")
            delay = (m.raw.get("settings") or {}).get("takerDelayMs")
            a_ex = await asyncio.to_thread(chain.usdc_allowance, me, ex) if ex else 0
            a_fm = await asyncio.to_thread(chain.usdc_allowance, me, fm) if fm else None
            ctf = await asyncio.to_thread(chain.ctf_approved, me, ex) if ex else False
            ok = a_ex > 100 and (a_fm is None or a_fm > 100) and ctf
            good &= ok
            out(f"  {_ok(ok)} {series} approvals: USDC->exchange ${a_ex:,.0f}, USDC->fee module "
                f"{'n/a' if a_fm is None else f'${a_fm:,.0f}'}, shares->exchange {ctf}; taker delay {delay} ms")
    finally:
        await v.close()
    return good


async def run(venues, out=print):
    out("Read-only check: no orders are placed, no transactions are sent.")
    g = geoblock()
    if "error" in g:
        out(f"\nLOCATION  ?   Polymarket location check failed: {g['error']}")
        loc_ok = False
    else:
        loc_ok = not g.get("blocked")
        out(f"\nLOCATION  {_ok(loc_ok)} Polymarket says blocked={g.get('blocked')} "
            f"(country {g.get('country')}, region {g.get('region')})")
        out("          Limitless publishes no location check; it does not accept orders from the US.")
    creds = load_trade_credentials(venues)
    res = {}
    if "polymarket" in venues:
        res["polymarket"] = await check_polymarket(creds, out)
    if "limitless" in venues:
        res["limitless"] = await check_limitless(creds, out)
    out("\nSUMMARY  " + ", ".join(f"{k}: {'ready' if v else 'not ready'}" for k, v in res.items())
        + f", location: {'ok' if loc_ok else 'not ok'}")
    return loc_ok and all(res.values())


async def set_mode(mode, out=print):
    from kbt.xvenue.live.venues import LimitlessVenue
    v = LimitlessVenue(load_trade_credentials(("limitless",)))
    await v.start()
    try:
        now = await v.set_trade_mode(mode)
        out(f"Limitless trading mode is now: {now}")
        return now == mode
    finally:
        await v.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--venue", choices=["polymarket", "limitless"], action="append",
                    help="check only this venue (repeatable; default both)")
    ap.add_argument("--set-eoa", action="store_true",
                    help="switch the Limitless profile to EOA trading mode (an account setting; undo with "
                         "--set-smart-wallet), then exit")
    ap.add_argument("--set-smart-wallet", action="store_true", help="switch Limitless back to smart-wallet mode")
    a = ap.parse_args(argv)
    if a.set_eoa or a.set_smart_wallet:
        raise SystemExit(0 if asyncio.run(set_mode("eoa" if a.set_eoa else "smartWallet")) else 1)
    ok = asyncio.run(run(tuple(a.venue or ("polymarket", "limitless"))))
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
