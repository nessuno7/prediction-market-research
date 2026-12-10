"""Order adapters: one small, common interface over the Polymarket and Limitless SDKs, plus a dry-run venue.

    await v.start()                      connect / authenticate
    await v.buy(leg)    -> Fill          taker buy of leg.shares of leg.token, never above leg.max_price
    await v.sell(token, shares, min_price, slug) -> Fill
    await v.cash()      -> float         dollars available to trade
    await v.close()

This module is the only place that sends orders. The SDKs are imported lazily so the bot's logic and tests
run without them. A Fill whose outcome is unknown (exception after sending, status never final) has
unknown=True: the bot then halts instead of guessing.
"""
import asyncio
import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

SCALE = 1e6
LIMITLESS_FINAL_WAIT_S = 6.0      # after eligibleAt, how long to poll for the final fill before calling it unknown


def now_ms():
    return int(time.time() * 1000)


@dataclass
class Leg:
    venue: str
    token: str
    shares: float            # shares to buy
    max_price: float         # worst price accepted (the deepest level the plan uses)
    usd: float               # planned pre-fee cost (shares x level prices)
    slug: Optional[str] = None
    order_type: str = "FOK"  # Polymarket: FOK fills all or nothing, FAK fills what it can (Limitless is always FAK)


@dataclass
class Fill:
    venue: str
    side: str
    token: str
    shares: float = 0.0
    usd: float = 0.0         # pre-fee dollars paid (buy) or received (sell)
    fee: float = 0.0
    status: str = ""
    order_id: str = ""
    error: str = ""
    sent_ms: int = 0
    done_ms: int = 0
    unknown: bool = False
    raw: str = ""            # the venue's response, trimmed, for checking how fills are reported
    timing: str = ""         # where the order's time went (Polymarket: preparing/signing vs sending)


    @property
    def avg_price(self):
        return self.usd / self.shares if self.shares else None


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _human(x):
    """Polymarket response amounts: decimal strings in dollars/shares; tolerate raw 6-decimal integers."""
    v = _num(x)
    return v / SCALE if v >= 1e5 else v


def _cents_down(x):
    return int(x * 100 + 1e-9) / 100


# ---------- Polymarket ----------

class PolymarketVenue:
    name = "polymarket"

    SETTLE_WAIT_S = 20.0          # how long a sell waits for an earlier buy of the same token to settle on-chain
    SELL_RETRY_S = 8.0            # then how long it retries while the balance still reads short

    def __init__(self, creds):
        self.creds = creds
        self.c = None
        self.pending = {}         # token -> buys matched but maybe not settled yet (AcceptedOrder)

    async def start(self):
        from polymarket import AsyncSecureClient
        self.c = await AsyncSecureClient.create(private_key=self.creds.pm_key.value, wallet=self.creds.pm_wallet)

    async def close(self):
        if self.c is not None:
            await self.c.close()

    async def cash(self):
        b = await self.c.get_balance_allowance(asset_type="COLLATERAL")
        return b.balance / SCALE

    async def closed_only(self):
        return await self.c.get_closed_only_mode()

    def _fill(self, side, token, r, sent):
        f = Fill(self.name, side, token, sent_ms=sent, done_ms=now_ms(), raw=repr(r)[:500])
        if not getattr(r, "ok", False):
            f.status, f.error = getattr(r, "code", "rejected"), getattr(r, "message", str(r))[:200]
            return f
        f.order_id, f.status = r.order_id, r.status
        if r.status == "matched":
            making, taking = _human(r.making_amount), _human(r.taking_amount)
            # BUY: we give dollars (making) and take shares (taking); SELL the reverse
            f.usd, f.shares = (making, taking) if side == "BUY" else (taking, making)
        elif r.status == "delayed":
            f.unknown, f.error = True, "accepted as delayed: fill not known at placement"
        else:                    # "live" would mean a resting order, which a FOK market order must not be
            f.unknown, f.error = True, f"unexpected status {r.status}"
        return f

    async def prepare(self, token):
        """Load the market's order details (tick size, fees, exchange) into the client's cache by signing an
        order that is never sent, so the first real order doesn't spend ~0.6 s fetching them."""
        await self.c.create_market_order(token_id=token, side="BUY", amount="1", max_price="0.5", order_type="FAK")

    async def buy(self, leg):
        sent = now_ms()
        t0 = time.perf_counter()
        t1 = None
        try:
            signed = await self.c.create_market_order(token_id=leg.token, side="BUY",
                                                      amount=str(_cents_down(leg.usd)),
                                                      max_price=str(round(leg.max_price, 2)),
                                                      order_type=leg.order_type)
            t1 = time.perf_counter()
            r = await self.c.post_order(signed)
        except Exception as e:
            f = self._error("BUY", leg.token, e, sent)
            f.timing = self._timing(t0, t1)
            return f
        f = self._fill("BUY", leg.token, r, sent)
        f.timing = self._timing(t0, t1)
        if f.shares > 0:
            self.pending.setdefault(leg.token, []).append(r)
        return f

    async def _settled(self, token):
        """Wait until earlier buys of `token` are on-chain: Polymarket matches at once but moves the shares a
        few seconds later, and a sell before that is refused for lack of balance."""
        for r in self.pending.pop(token, []):
            try:
                await self.c.wait_for_order_fill_settlement(r, timeout_s=self.SETTLE_WAIT_S)
            except Exception:
                pass              # the sell retries below still cover a slow or unreported settlement

    async def sell(self, token, shares, min_price, slug=None):
        sent = now_ms()
        await self._settled(token)
        end = time.time() + self.SELL_RETRY_S
        while True:
            try:
                r = await self.c.place_market_order(token_id=token, side="SELL",
                                                    shares=str(int(shares * 100) / 100),
                                                    min_price=str(round(min_price, 2)), order_type="FAK")
            except Exception as e:
                f = self._error("SELL", token, e, sent)
            else:
                f = self._fill("SELL", token, r, sent)
            if "not enough balance" not in f.error or time.time() > end:
                return f
            await asyncio.sleep(1.0)

    CLAIM_WAIT_S = 120.0

    @staticmethod
    def _timing(t0, t1):
        t2 = time.perf_counter()
        if t1 is None:
            return f"failed while preparing after {1000 * (t2 - t0):.0f} ms"
        return f"prepare {1000 * (t1 - t0):.0f} ms, send {1000 * (t2 - t1):.0f} ms"

    async def claim(self, done=()):
        """Redeem every resolved position that pays something (winning shares) into cash. Gas-free for this
        account type. Skips condition ids in `done` (already claimed, the positions list may lag). Returns
        [(condition id, slug, dollars, outcome or error)]."""
        page = await self.c.list_positions(user=self.creds.pm_wallet, status="REDEEMABLE", page_size=100).first_page()
        out = []
        for p in page.items:
            value = float(p.current_value or 0)
            if value <= 0 or p.condition_id in done:
                continue
            try:
                h = await self.c.redeem_positions(condition_id=p.condition_id)
                res = await asyncio.wait_for(h.wait(), self.CLAIM_WAIT_S)
                out.append((p.condition_id, p.slug, value, str(getattr(res, "status", res))[:80]))
            except Exception as e:
                out.append((p.condition_id, p.slug, value, f"error {type(e).__name__}: {e}"[:200]))
        return out

    def _error(self, side, token, e, sent):
        """A refusal the server answered (RequestRejectedError) or a check before signing (UserInputError)
        means nothing traded; any other error may have happened after the order went out."""
        from polymarket.errors import RequestRejectedError, UserInputError
        refused = isinstance(e, (RequestRejectedError, UserInputError))
        return Fill(self.name, side, token, status="rejected" if refused else "error",
                    error=f"{type(e).__name__}: {e}"[:300], sent_ms=sent, done_ms=now_ms(), unknown=not refused)


# ---------- Limitless ----------

def _iso_ms(s):
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


class LimitlessVenue:
    name = "limitless"

    def __init__(self, creds):
        self.creds = creds
        self.http = self.oc = self.account = None
        self.pending = {}         # token -> order ids of buys matched but maybe not on-chain yet
        self.nothing_to_claim = set()   # resolved markets where the wallet holds no winning shares

    async def start(self):
        from eth_account import Account
        from limitless_sdk.api import HttpClient
        from limitless_sdk.markets import MarketFetcher
        from limitless_sdk.orders import OrderClient
        from limitless_sdk.types import HMACCredentials
        self.http = HttpClient(hmac_credentials=HMACCredentials(tokenId=self.creds.lim_token_id.value,
                                                                secret=self.creds.lim_secret.value))
        self.account = Account.from_key(self.creds.lim_key.value)
        self.fetcher = MarketFetcher(self.http)
        self.oc = OrderClient(self.http, self.account, market_fetcher=self.fetcher)

    async def close(self):
        if self.http is not None:
            await self.http.close()

    @property
    def address(self):
        return self.account.address

    async def profile(self):
        return await self.http.get("/profiles/me")

    async def cash(self):
        from kbt.xvenue.live import chain
        return await asyncio.to_thread(chain.usdc_balance, self.address)

    async def set_trade_mode(self, mode="eoa"):
        """PUT /profiles {"tradeWalletOption": mode} (an account setting; reversible with "smartWallet")."""
        import json
        import aiohttp
        body = json.dumps({"tradeWalletOption": mode})
        headers = self.http._prepare_headers("PUT", "/profiles", body)
        headers["Content-Type"] = "application/json"
        async with aiohttp.ClientSession() as s:
            async with s.put(f"{self.http.base_url}/profiles", data=body, headers=headers) as r:
                if r.status >= 400:
                    raise RuntimeError(f"PUT /profiles: HTTP {r.status} {(await r.text())[:200]}")
        return (await self.profile()).get("tradeWalletOption")

    async def prepare(self, slug):
        """Cache the market's venue (exchange address) so the first order doesn't fetch it."""
        await self.fetcher.get_market(slug)

    async def _order(self, side_name, token, shares, price, slug):
        from limitless_sdk.types import OrderType, Side
        side = Side.BUY if side_name == "BUY" else Side.SELL
        sent = now_ms()
        f = Fill(self.name, side_name, token, sent_ms=sent)
        try:
            r = await self.oc.create_order(token_id=token, side=side, order_type=OrderType.FAK, market_slug=slug,
                                           price=round(price, 3), size=round(shares, 3))
        except Exception as e:
            f.done_ms, f.error = now_ms(), f"{type(e).__name__}: {e}"[:200]
            # a 4xx means the server refused it (nothing traded); anything else may have gone through
            code = getattr(e, "status_code", None)
            f.unknown = not (isinstance(code, int) and 400 <= code < 500)
            f.status = f"http_{code}" if code else "error"
            return f
        f.order_id = str(getattr(r.order, "id", "") or "")
        f.raw = repr(r.execution)[:500]
        ex = r.execution
        if ex is not None and ex.settlement_status == "DELAYED":
            ex = await self._final(f.order_id, ex.eligible_at)
            f.raw = f"after the taker delay: {ex}"[:500]
            if ex is None:
                f.done_ms, f.unknown, f.status = now_ms(), True, "DELAYED"
                f.error = "no final state after the taker delay"
                return f
        self._apply(f, ex)
        f.done_ms = now_ms()
        return f

    @staticmethod
    def _apply(f, ex):
        """Fill amounts from an execution (SDK model or the status-batch dict)."""
        get = (lambda o, a, k: o.get(k)) if isinstance(ex, dict) else (lambda o, a, k: getattr(o, a, None))
        if ex is None:
            f.status = "UNMATCHED"
            return
        f.status = get(ex, "settlement_status", "settlementStatus") or ""
        tot = get(ex, "totals_raw", "totalsRaw")
        if f.status == "FAILED" or not tot:
            return
        g = (lambda k, a: tot.get(k)) if isinstance(tot, dict) else (lambda k, a: getattr(tot, a, None))
        f.shares = _num(g("contractsGross", "contracts_gross")) / SCALE
        f.usd = _num(g("usdGross", "usd_gross")) / SCALE
        f.fee = _num(g("usdFee", "usd_fee")) / SCALE

    async def _final(self, order_id, eligible_at):
        """Poll POST /orders/status/batch from eligibleAt until the order leaves DELAYED."""
        due = _iso_ms(eligible_at or "") or now_ms()
        await asyncio.sleep(max(0.0, (due - now_ms()) / 1000) + 0.05)
        end = time.time() + LIMITLESS_FINAL_WAIT_S
        while time.time() < end:
            try:
                js = await self.http.post("/orders/status/batch", {"items": [{"orderId": order_id}]})
                res = (js.get("results") or [{}])[0]
                ex = (res.get("data") or {}).get("execution") if res.get("status") == "found" else None
                if ex and ex.get("settlementStatus") not in ("DELAYED", None):
                    return ex
            except Exception:
                pass
            await asyncio.sleep(0.15)
        return None

    SETTLE_WAIT_S = 20.0          # how long a sell waits for an earlier buy of the same token to be mined
    SELL_RETRY_S = 8.0            # then how long it retries while the share balance still reads short
    ONCHAIN = ("MINED", "CONFIRMED", "FAILED")

    async def buy(self, leg):
        # A Limitless buy spends price x size and returns as many shares as that buys (more when the book is
        # cheaper than the limit). Size it so the spend is the planned cost: on the book the plan saw, that
        # buys leg.shares; the limit price still caps every share.
        size = math.floor(leg.usd / leg.max_price * 1000) / 1000 if leg.max_price else leg.shares
        f = await self._order("BUY", leg.token, min(size, leg.shares), leg.max_price, leg.slug)
        if f.shares > 0 and f.order_id:
            self.pending.setdefault(leg.token, []).append(f.order_id)
        return f

    async def _settled(self, token):
        """Wait until earlier buys of `token` are mined: a match is reported first and the shares reach the
        wallet with the on-chain settlement, and a sell before that is refused for lack of balance."""
        ids = self.pending.pop(token, [])
        end = time.time() + self.SETTLE_WAIT_S
        while ids and time.time() < end:
            try:
                js = await self.http.post("/orders/status/batch", {"items": [{"orderId": i} for i in ids]})
                done = set()
                for res in js.get("results") or []:
                    ex = (res.get("data") or {}).get("execution") or {}
                    if ex.get("settlementStatus") in self.ONCHAIN:
                        done.add(res.get("orderId"))
                ids = [i for i in ids if i not in done]
            except Exception:
                pass
            if ids:
                await asyncio.sleep(0.5)

    async def _history(self, pages=3):
        out, cursor = [], None
        for _ in range(pages):
            h = await self.http.get("/portfolio/history" + (f"?cursor={cursor}" if cursor else ""))
            out += h.get("data") or []
            cursor = h.get("nextCursor")
            if not cursor:
                break
        return out

    async def claim(self, done=(), send=True):
        """Claim resolved winnings (with send=False, only report what would be claimed): for each market bought recently (account history) and not claimed yet,
        if the market is resolved on-chain and the wallet holds winning shares, send redeemPositions from the
        wallet, the same transaction the website sends (a fraction of a cent of ETH gas on Base). Skips
        condition ids in `done`. Returns [(condition id, slug, dollars, outcome or error)]."""
        from kbt.xvenue import limitless
        from kbt.xvenue.live import chain
        hist = await self._history()
        claimed = {(e.get("market") or {}).get("slug") for e in hist if e.get("strategy") == "Claim"}
        bought = []
        for e in hist:
            slug = (e.get("market") or {}).get("slug")
            if (slug and "Buy" in (e.get("strategy") or "") and slug not in claimed and slug not in bought
                    and slug not in self.nothing_to_claim):
                bought.append(slug)
        out = []
        for slug in bought:
            cid = None
            try:
                m = await asyncio.to_thread(limitless.get_market, slug)
                cid, win = m.raw.get("conditionId"), m.raw.get("winningOutcomeIndex")
                if not cid or cid in done or win is None:
                    continue
                if not await asyncio.to_thread(chain.resolved_on_chain, cid):
                    continue
                value = await asyncio.to_thread(chain.ctf_balance, self.address, m.token_ids[int(win)])
                if value < 0.000001:
                    self.nothing_to_claim.add(slug)
                    continue
                if not send:
                    out.append((cid, slug, value, "claimable"))
                    continue
                h, ok = await asyncio.to_thread(chain.send_tx, self.creds.lim_key.value, chain.CTF_BASE,
                                                chain.redeem_data(cid))
                out.append((cid, slug, value, {True: "confirmed", False: "error: reverted",
                                               None: "sent, not yet mined"}[ok] + f" {h}"))
            except Exception as e:
                out.append((cid, slug, 0.0, f"error {type(e).__name__}: {e}"[:200]))
        return out

    async def sell(self, token, shares, min_price, slug=None):
        await self._settled(token)
        end = time.time() + self.SELL_RETRY_S
        while True:
            f = await self._order("SELL", token, shares, min_price, slug)
            if "Insufficient conditional token balance" not in f.error or time.time() > end:
                return f
            await asyncio.sleep(1.0)


# ---------- dry run ----------

class DryVenue:
    """Places nothing. Reports every buy as filled at the planned prices (an optimistic fill: the paper
    trading in the recorder measures what reaction delays cost) and every sell at its limit price."""

    def __init__(self, name, cash=50.0, log=print):
        self.name, self._cash, self.log = name, cash, log

    async def start(self):
        pass

    async def close(self):
        pass

    async def cash(self):
        return self._cash

    async def prepare(self, slug):
        pass

    async def buy(self, leg):
        t = now_ms()
        self._cash -= leg.usd
        return Fill(self.name, "BUY", leg.token, leg.shares, leg.usd, status="dry", sent_ms=t, done_ms=t)

    async def claim(self, done=()):
        return []

    async def sell(self, token, shares, min_price, slug=None):
        t = now_ms()
        self._cash += shares * min_price
        return Fill(self.name, "SELL", token, shares, shares * min_price, status="dry", sent_ms=t, done_ms=t)
