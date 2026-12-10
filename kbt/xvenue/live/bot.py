"""Capped Polymarket x Limitless arbitrage bot for BTC 5m / 15m. Dry run unless --live.

    python -m kbt.xvenue.live.bot                 # dry run: live books, no orders, simulated fills
    python -m kbt.xvenue.live.bot --live          # real orders (asks you to type LIVE first)

How it trades: the stream keeps both venues' books. When buying YES on one venue and NO on the other costs
less than $1 per share after fees, the bot plans a trade on the current books (capped at --max-trade dollars,
walking only levels that clear --min-edge). It buys on Limitless (a fill-and-kill order at the deepest
planned price; Limitless holds taker orders 250-500 ms before matching) and on Polymarket (fill-and-kill at the
planned prices) at the same time; with --limitless-first it waits for the Limitless fill and then buys exactly
that on Polymarket (paying up to --hedge-slip over plan). Shares left unmatched are sold back, trying at 3, 6
and 10 cents under their fill price; what still doesn't sell is held to resolution. One trade per opportunity episode.

Limits: --max-trade (default $10 for both legs together), --max-open (2 trades not yet settled), and a daily
loss stop (--max-daily-loss $15, realized: unwinds and settled trades). Settlement P&L comes from each venue's
actual resolution, so a market that resolves differently on the two venues shows up as a loss.

Any order whose outcome can't be known (an error after sending, Limitless never reporting a final state)
halts the bot; check the positions on the websites, then restart with --clear-halt.

Live mode claims resolved winnings on both venues every 5 minutes and after each settlement (Limitless:
a redeem transaction from the wallet, a fraction of a cent of ETH gas on Base).

Log: data/xvenue/live/<mode>/<UTC date>/attempts.csv.gz and settled.csv.gz; state in data/xvenue/live/<mode>/state.json.
"""
import argparse
import asyncio
import json
import math
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Dict, Optional

from kbt.xvenue import limitless, polymarket
from kbt.xvenue.live.venues import DryVenue, Fill, Leg, now_ms
from kbt.xvenue.stream import Sink, Stream, scfg, unit_fee
from kbt.xvenue.http import cfg

SERIES = ("btc-5min-price", "btc-15min-price")
MIN_SHARES = {"polymarket": 5.0, "limitless": 0.01}      # smallest order each venue takes (Polymarket orderMinSize)
MIN_USD = {"polymarket": 1.0, "limitless": 0.0}          # Polymarket refuses marketable buys under $1
TICK = {"polymarket": 0.01, "limitless": 0.001}

ATTEMPT_COLS = ["recv_ms", "decided_ms", "done_ms", "mode", "trade_id", "series", "group_key", "close_ms",
                "yes_venue", "no_venue", "yes_token", "no_token", "plan_shares", "plan_yes_usd", "plan_no_usd",
                "plan_fee", "plan_profit", "plan_edge", "plan_yes_max", "plan_no_max",
                "yes_status", "yes_shares", "yes_usd", "yes_fee", "yes_ms", "yes_error",
                "no_status", "no_shares", "no_usd", "no_fee", "no_ms", "no_error",
                "matched", "unwind_venue", "unwind_shares_wanted", "unwind_status", "unwind_shares", "unwind_usd",
                "unwind_error", "held_yes", "held_no", "cost", "result"]
SETTLE_COLS = ["recv_ms", "trade_id", "mode", "series", "close_ms", "held_yes", "held_no", "yes_won", "no_won",
               "payout", "cost", "pnl", "realized_today"]


@dataclass
class Limits:
    max_trade_usd: float = 10.0
    max_open: int = 2
    max_daily_loss: float = 15.0
    min_edge: float = 0.01            # per share, after fees, for every level the plan uses
    min_profit: float = 0.05          # dollars per trade
    min_s_to_close: float = 30.0      # hedges near the close rarely work (paper: 6-8% within a minute)
    max_book_age_ms: int = 3000
    fee_reserve: float = 0.06         # cash kept aside for fees, as a fraction of a leg's cost
    together: bool = True             # send both legs at once (else Limitless first, then Polymarket for its fill)
    hedge_slip: float = 0.03          # Limitless-first only: Polymarket may pay this much over plan to match
    unwind_slips: tuple = (0.03, 0.06, 0.10)   # sell-back tries, each down to this much under the fill price
    claim_every_s: float = 300.0      # how often to claim resolved winnings (and right after a settlement)
    series: tuple = SERIES


@dataclass
class Plan:
    shares: float
    yes_usd: float
    no_usd: float
    fee: float
    yes_max: float
    no_max: float
    edge: float

    @property
    def cost(self):
        return self.yes_usd + self.no_usd + self.fee

    @property
    def profit(self):
        return self.shares - self.cost


def plan_trade(yes_asks, no_asks, fee_yes, fee_no, max_usd, min_edge, step=0.01):
    """Buy YES along yes_asks and NO along no_asks [(price, size)] while a share of both earns >= min_edge
    after fees and the total cost stays within max_usd. Shares are floored to `step`. None if nothing."""
    a = [list(x) for x in yes_asks]
    b = [list(x) for x in no_asks]
    shares = yu = nu = fee = 0.0
    first = ymax = nmax = None
    while a and b:
        pa, pb = a[0][0], b[0][0]
        fa, fb = fee_yes(pa), fee_no(pb)
        if fa is None or fb is None:
            return None
        unit_cost = pa + pb + fa + fb
        if first is None:
            first = 1 - unit_cost
        if 1 - unit_cost < min_edge:
            break
        room = (max_usd - (yu + nu + fee)) / unit_cost
        q = min(a[0][1], b[0][1], room)
        if q <= 1e-9:
            break
        shares += q
        yu, nu, fee = yu + q * pa, nu + q * pb, fee + q * (fa + fb)
        ymax, nmax = pa, pb
        a[0][1] -= q
        b[0][1] -= q
        if a[0][1] <= 1e-9:
            a.pop(0)
        if b[0][1] <= 1e-9:
            b.pop(0)
        if q >= room - 1e-9:
            break
    floored = math.floor(shares / step + 1e-9) * step
    if floored <= 0:
        return None
    k = floored / shares
    return Plan(round(floored, 6), yu * k, nu * k, fee * k, ymax, nmax, first)


def token_for(m, side):
    """Token id that pays if the group's YES (side='yes') or NO resolves true, on member m's venue."""
    i = (1 if m.flip else 0) if side == "yes" else (0 if m.flip else 1)
    return m.market.token_ids[i]


def winner(venue, market_id):
    """Winning outcome index of a resolved market, else None."""
    if venue == "polymarket":
        m = polymarket.get_market(market_id)
        px = m.raw.get("outcomePrices")
        px = json.loads(px) if isinstance(px, str) else px
        if m.raw.get("closed") and px and sorted(float(p) for p in px) == [0.0, 1.0]:
            return [float(p) for p in px].index(1.0)
        return None
    m = limitless.get_market(market_id)
    if str(m.raw.get("status", "")).upper() == "RESOLVED" and m.raw.get("winningOutcomeIndex") is not None:
        return int(m.raw["winningOutcomeIndex"])
    return None


def hedge_usd(asks, shares, cap):
    """Dollars to spend to buy `shares` along `asks` [(price, size)] at prices <= cap; shares the book does not
    show within the cap are priced at the cap, so the order can still take them if they appear."""
    left, usd = shares, 0.0
    for px, q in asks:
        if px > cap + 1e-9 or left <= 1e-9:
            break
        take = min(q, left)
        usd, left = usd + take * px, left - take
    return usd + max(left, 0.0) * cap


def _floor_tick(x, tick):
    """x floored to the tick, as a clean decimal (0.41, not 0.41000000000000003: venues refuse extra digits)."""
    return round(math.floor(x / tick + 1e-9) * tick, 6)


class Bot:
    def __init__(self, venues, limits=None, live=False, root=None, log=print, clear_halt=False):
        self.v = venues
        self.lim = limits or Limits()
        self.live = live
        self.mode = "live" if live else "dry"
        self.root = Path(root or cfg().paths.raw_dir.parent / "xvenue" / "live") / self.mode
        self.log = log
        self.attempts = Sink(self.root, "attempts", ATTEMPT_COLS)
        self.settled = Sink(self.root, "settled", SETTLE_COLS)
        self.state_path = self.root / "state.json"
        self.state = self._load_state()
        if clear_halt:
            self.state["halted"] = None
        self.cash: Dict[str, float] = {}
        self.inflight = set()               # group keys with an execution running
        self.done_eps = set()               # opportunity keys already traded this episode
        self.tasks = set()
        self.skips = Counter()
        self.prepared = set()
        self.stream = None
        self.claimed = set()                # condition ids already claimed this run
        self.claim_task = None
        self.last_claim = 0.0

    # --- state ---

    def _load_state(self):
        st = {"day": str(date.today()), "realized_today": 0.0, "halted": None, "open": [], "n": 0}
        if self.state_path.exists():
            st.update(json.loads(self.state_path.read_text()))
        return st

    def _save(self):
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.state_path)

    def _roll_day(self):
        today = str(date.today())
        if self.state["day"] != today:
            self.state.update(day=today, realized_today=0.0)
            self._save()

    def halt(self, why):
        self.state["halted"] = why
        self._save()
        self.log(f"HALTED: {why}. Check both venues' positions, then restart with --clear-halt.")

    def blocked(self):
        """Why no new trade may start now, or None."""
        self._roll_day()
        if self.state["halted"]:
            return "halted"
        if self.state["realized_today"] <= -self.lim.max_daily_loss:
            return "daily_loss_stop"
        if len(self.state["open"]) + len(self.inflight) >= self.lim.max_open:
            return "max_open"
        return None

    # --- deciding ---

    def on_opp(self, k, my, mn, recv_ms, hit):
        """Stream callback. k = (group key, yes venue, no venue)."""
        if hit is None:
            self.done_eps.discard(k)
            return
        if k in self.done_eps:
            return
        lm = my if my.venue == "limitless" else mn
        if my.venue == mn.venue or {my.venue, mn.venue} != {"polymarket", "limitless"}:
            return
        if lm.market.series not in self.lim.series:
            return
        ctx, why = self.decide(k, my, mn, recv_ms)
        if ctx is None:
            self.skips[why] += 1
            return
        self.done_eps.add(k)
        self.inflight.add(k[0])
        t = asyncio.get_running_loop().create_task(self.execute(ctx))
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    def decide(self, k, my, mn, recv_ms):
        why = self.blocked()
        if why:
            return None, why
        gk = k[0]
        if gk in self.inflight:
            return None, "inflight"
        now = now_ms()
        close_ms = min(c for c in (my.market.close_ts_ms, mn.market.close_ts_ms) if c)
        if (close_ms - now) / 1000 < self.lim.min_s_to_close:
            return None, "near_close"
        s = self.stream
        for m in (my, mn):
            b = s.books.get(m.key)
            if b is None or b.recv_ms is None or now - b.recv_ms > self.lim.max_book_age_ms:
                return None, "stale_book"
        ty, tn = s.common_top(my), s.common_top(mn)
        if ty is None or tn is None:
            return None, "no_book"
        yes_asks = ty[1]
        no_asks = tuple((round(1 - p, 10), q) for p, q in tn[0])
        p = plan_trade(yes_asks, no_asks, lambda x: unit_fee(my.venue, x, my.market.fee),
                       lambda x: unit_fee(mn.venue, x, mn.market.fee), self.lim.max_trade_usd, self.lim.min_edge)
        if p is None:
            return None, "no_plan"
        if p.shares < max(MIN_SHARES[my.venue], MIN_SHARES[mn.venue]):
            return None, "too_small"
        if p.yes_usd < MIN_USD[my.venue] + 0.01 or p.no_usd < MIN_USD[mn.venue] + 0.01:
            return None, "too_small_usd"
        if p.profit < self.lim.min_profit:
            return None, "low_profit"
        for v, usd in ((my.venue, p.yes_usd), (mn.venue, p.no_usd)):
            if usd * (1 + self.lim.fee_reserve) > self.cash.get(v, 0.0):
                return None, f"cash_{v}"
        self.state["n"] += 1
        tid = f"{self.mode}-{int(time.time())}-{self.state['n']}"
        legs = (Leg(my.venue, token_for(my, "yes"), p.shares, p.yes_max, p.yes_usd, my.market.slug),
                Leg(mn.venue, token_for(mn, "no"), p.shares, p.no_max, p.no_usd, mn.market.slug))
        return {"k": k, "my": my, "mn": mn, "plan": p, "legs": legs, "recv_ms": recv_ms, "decided_ms": now,
                "close_ms": close_ms, "id": tid, "series": (my if my.venue == "limitless" else mn).market.series}, None

    # --- executing ---

    def _fee(self, m, f):
        """The fill's fee: as the venue reported it, else estimated from the venue's fee schedule."""
        if f.fee or not f.shares:
            return f.fee
        u = unit_fee(m.venue, f.avg_price, m.market.fee)
        return f.shares * (u or 0.0)

    def _asks(self, m, side):
        """Current asks [(price, size)] for buying `side` ("yes"/"no", group terms) on member m."""
        top = self.stream.common_top(m) if self.stream else None
        if top is None:
            return []
        return list(top[1]) if side == "yes" else [(round(1 - px, 10), q) for px, q in top[0]]

    def _record(self, row, tag, m, f):
        f.fee = self._fee(m, f)
        row.update({f"{tag}_status": f.status, f"{tag}_shares": f.shares, f"{tag}_usd": round(f.usd, 4),
                    f"{tag}_fee": round(f.fee, 4), f"{tag}_ms": f.done_ms - f.sent_ms, f"{tag}_error": f.error})
        self.cash[f.venue] = self.cash.get(f.venue, 0.0) - f.usd - f.fee

    async def _unwind(self, big, m, extra):
        """Sell `extra` shares of fill `big` back, retrying at wider prices (Limits.unwind_slips). Returns
        (shares sold, dollars received after fees, status text, error text, unknown?)."""
        venue = self.v[big.venue]
        tick = TICK[big.venue]
        sold = got = 0.0
        status, err, tries = "", "", 0
        for slip in self.lim.unwind_slips:
            left = round(extra - sold, 6)
            if left < MIN_SHARES[big.venue] or left < 0.01:
                break
            if tries:
                await asyncio.sleep(0.5)
            tries += 1
            min_px = round(max(tick, _floor_tick(big.avg_price - slip, tick)), 3)
            u = await venue.sell(big.token, left, min_px, m.market.slug)
            u.fee = self._fee(m, u)
            status, err = u.status, u.error
            if u.unknown:
                return sold, got, f"{status} (try {tries})", err, True
            sold += u.shares
            got += u.usd - u.fee
        return sold, got, f"{status} ({tries} {'try' if tries == 1 else 'tries'})", err, False

    async def _limitless_then_polymarket(self, c, row, lt, pt, lm, ll, pm, pl):
        """Limitless first, then Polymarket for exactly the shares Limitless filled. Returns (fl, fp), or
        (None, None) after halting on an unknown fill."""
        fl = await self.v[lm.venue].buy(ll)
        self._record(row, lt, lm, fl)
        if fl.unknown:
            row["result"] = "unknown_fill"
            self.halt(f"trade {c['id']}: Limitless fill unknown ({fl.error or fl.status})")
            return None, None
        want = round(fl.shares, 6)
        fp = Fill(pm.venue, "BUY", pl.token, status="not_sent")
        if want >= 0.01:
            cap = min(0.99, _floor_tick(pl.max_price + self.lim.hedge_slip + 1e-9, TICK[pm.venue]))
            usd = hedge_usd(self._asks(pm, pt), want, cap) + 0.01
            if want < MIN_SHARES[pm.venue] or usd < MIN_USD[pm.venue] + 0.01:
                fp.status = "below_min_size"
            else:
                fp = await self.v[pm.venue].buy(Leg(pm.venue, pl.token, want, cap, usd, pl.slug, "FAK"))
        self._record(row, pt, pm, fp)
        if fp.timing:
            self.log(f"[{self.mode}] {c['id']} Polymarket hedge: {fp.status} {fp.shares:g} sh "
                     f"({fp.timing}); Limitless took {fl.done_ms - fl.sent_ms} ms")
        if fp.unknown:
            row["result"] = "unknown_fill"
            self.halt(f"trade {c['id']}: Polymarket hedge fill unknown ({fp.error or fp.status})")
            return None, None
        return fl, fp

    async def execute(self, c):
        """Buy both legs (at once by default, or Limitless first: see Limits.together); whatever is left
        unmatched is sold back."""
        my, mn, p = c["my"], c["mn"], c["plan"]
        ly, ln = c["legs"]
        row = {"recv_ms": c["recv_ms"], "decided_ms": c["decided_ms"], "mode": self.mode, "trade_id": c["id"],
               "series": c["series"], "group_key": c["k"][0], "close_ms": c["close_ms"], "yes_venue": my.venue,
               "no_venue": mn.venue, "yes_token": ly.token, "no_token": ln.token, "plan_shares": p.shares,
               "plan_yes_usd": round(p.yes_usd, 4), "plan_no_usd": round(p.no_usd, 4), "plan_fee": round(p.fee, 4),
               "plan_profit": round(p.profit, 4), "plan_edge": round(p.edge, 4), "plan_yes_max": p.yes_max,
               "plan_no_max": p.no_max}
        side = {"yes": (my, ly), "no": (mn, ln)}
        lt = "yes" if my.venue == "limitless" else "no"
        pt = "no" if lt == "yes" else "yes"
        (lm, ll), (pm, pl) = side[lt], side[pt]
        try:
            if self.lim.together:
                # both at once: Polymarket (fill what it can, at plan prices) lands in ~0.4 s while the gap is
                # most likely still there; Limitless fills after its hold or not. A Polymarket surplus is then
                # sold back on its liquid book.
                pleg = Leg(pm.venue, pl.token, pl.shares, pl.max_price, pl.usd, pl.slug, "FAK")
                fl, fp = await asyncio.gather(self.v[lm.venue].buy(ll), self.v[pm.venue].buy(pleg))
                self._record(row, lt, lm, fl)
                self._record(row, pt, pm, fp)
                if fp.timing:
                    self.log(f"[{self.mode}] {c['id']} Polymarket: {fp.status} {fp.shares:g} sh ({fp.timing}); "
                             f"Limitless: {fl.status} {fl.shares:g} sh in {fl.done_ms - fl.sent_ms} ms")
                if fl.unknown or fp.unknown:
                    row["result"] = "unknown_fill"
                    self.halt(f"trade {c['id']}: fill unknown (Limitless: {fl.error or fl.status}; "
                              f"Polymarket: {fp.error or fp.status})")
                    return
            else:
                fl, fp = await self._limitless_then_polymarket(c, row, lt, pt, lm, ll, pm, pl)
                if fl is None:
                    return
            fy, fn = (fl, fp) if lt == "yes" else (fp, fl)
            held = {"yes": fy.shares, "no": fn.shares}
            cost = fy.usd + fy.fee + fn.usd + fn.fee
            matched = min(fy.shares, fn.shares)
            row["matched"] = matched
            big, m_big, tag = (fy, my, "yes") if fy.shares > fn.shares else (fn, mn, "no")
            extra = round(abs(fy.shares - fn.shares), 6)
            if extra >= 0.01:
                row.update(unwind_venue=big.venue, unwind_shares_wanted=extra)
                if extra < MIN_SHARES[big.venue]:
                    row["unwind_status"] = "below_min_size_held"
                else:
                    sold, got, st, err, unknown = await self._unwind(big, m_big, extra)
                    row.update(unwind_status=st, unwind_shares=round(sold, 6), unwind_usd=round(got, 4),
                               unwind_error=err)
                    held[tag] -= sold
                    cost -= got
                    self.cash[big.venue] = self.cash.get(big.venue, 0.0) + got
                    if unknown:
                        row["result"] = "unknown_unwind"
                        self.halt(f"trade {c['id']}: sell-back outcome unknown ({err or st})")
                        return
            row.update(held_yes=round(held["yes"], 6), held_no=round(held["no"], 6), cost=round(cost, 6))
            if fy.shares == 0 and fn.shares == 0:
                row["result"] = "no_fill"
                return
            row["result"] = "hedged" if extra < 0.01 else ("partial" if matched > 0 else "one_leg")
            trade = {"id": c["id"], "series": c["series"], "close_ms": c["close_ms"], "cost": cost,
                     "legs": [[my.venue, my.market.market_id, my.market.token_ids.index(ly.token), held["yes"]],
                              [mn.venue, mn.market.market_id, mn.market.token_ids.index(ln.token), held["no"]]]}
            if held["yes"] < 0.01 and held["no"] < 0.01:
                self._book_settlement(trade, None, None, 0.0)       # fully unwound: done now
            else:
                self.state["open"].append(trade)
                self._save()
        except Exception as e:
            row["result"] = f"error: {type(e).__name__}: {e}"[:300]
            self.halt(f"trade {c['id']}: unexpected error {type(e).__name__}")
        finally:
            self.inflight.discard(c["k"][0])
            row["done_ms"] = now_ms()
            self.attempts.add(row)
            self.attempts.flush()
            self.log(f"[{self.mode}] {c['id']} {c['series']} buy YES@{my.venue} NO@{mn.venue}: plan "
                     f"{p.shares:g} sh, cost ${p.cost:.2f}, profit ${p.profit:.2f} -> {row.get('result')} "
                     f"(yes {row.get('yes_shares')} {row.get('yes_status')}, no {row.get('no_shares')} "
                     f"{row.get('no_status')}" + (f", sold back {row.get('unwind_shares')} {row.get('unwind_status')}"
                                                  if row.get("unwind_status") else "") + ")")

    # --- settling ---

    def _book_settlement(self, t, yes_won, no_won, payout):
        pnl = payout - t["cost"]
        self.state["realized_today"] += pnl
        self.state["open"] = [o for o in self.state["open"] if o["id"] != t["id"]]
        self._save()
        self.settled.add({"recv_ms": now_ms(), "trade_id": t["id"], "mode": self.mode, "series": t["series"],
                          "close_ms": t["close_ms"], "held_yes": t["legs"][0][3], "held_no": t["legs"][1][3],
                          "yes_won": yes_won, "no_won": no_won, "payout": round(payout, 6),
                          "cost": round(t["cost"], 6), "pnl": round(pnl, 6),
                          "realized_today": round(self.state["realized_today"], 6)})
        self.settled.flush()
        self.log(f"[{self.mode}] settled {t['id']}: payout ${payout:.2f}, cost ${t['cost']:.2f}, pnl ${pnl:+.2f}; "
                 f"today ${self.state['realized_today']:+.2f}")
        if self.state["realized_today"] <= -self.lim.max_daily_loss:
            self.log(f"daily loss stop reached (${self.state['realized_today']:.2f}): no new trades today")

    async def settle_once(self, wait_s=60):
        for t in list(self.state["open"]):
            if now_ms() < t["close_ms"] + wait_s * 1000:
                continue
            won, payout = [], 0.0
            for venue, market_id, idx, held in t["legs"]:
                try:
                    w = await asyncio.to_thread(winner, venue, market_id)
                except Exception:
                    w = None
                if w is None:
                    break
                won.append(w == idx)
                payout += held if w == idx else 0.0
            else:
                self._book_settlement(t, won[0], won[1], payout)

    # --- loops ---

    async def claim(self):
        """Claim resolved winnings on every venue that needs it. Never halts trading: a failure is logged and
        tried again next time."""
        self.last_claim = time.time()
        for name, v in self.v.items():
            try:
                res = await v.claim(self.claimed)
            except Exception as e:
                self.log(f"[{self.mode}] {name}: claim check failed ({type(e).__name__}: {str(e)[:120]})")
                continue
            for cid, slug, usd, outcome in res:
                if not outcome.startswith("error"):
                    self.claimed.add(cid)
                self.log(f"[{self.mode}] {name}: claimed ${usd:.2f} from {slug}: {outcome}")

    def maybe_claim(self, force=False):
        if not self.live or (self.claim_task and not self.claim_task.done()):
            return
        if force or time.time() - self.last_claim >= self.lim.claim_every_s:
            self.claim_task = asyncio.get_running_loop().create_task(self.claim())

    async def refresh_cash(self):
        for name, v in self.v.items():
            try:
                self.cash[name] = await v.cash()
            except Exception as e:
                self.log(f"{name}: cash read failed ({type(e).__name__})")

    async def housekeeping(self, every_s=30):
        while True:
            await asyncio.sleep(every_s)
            n_open = len(self.state["open"])
            await self.settle_once()
            self.maybe_claim(force=len(self.state["open"]) < n_open)
            if self.live:
                await self.refresh_cash()
            for m in list(self.stream.members.values()) if self.stream else []:
                keys = [m.market.slug] if m.venue == "limitless" else list(m.market.token_ids)
                for key in keys:
                    if m.venue not in ("limitless", "polymarket") or key in self.prepared:
                        continue
                    self.prepared.add(key)
                    try:
                        await self.v[m.venue].prepare(key)
                    except Exception as e:
                        self.log(f"[{self.mode}] {m.venue}: preparing {key[:20]} failed ({type(e).__name__})")
            top = ", ".join(f"{k} {n}" for k, n in self.skips.most_common(5))
            self.log(f"[{self.mode}] cash " + ", ".join(f"{k} ${v:.2f}" for k, v in self.cash.items())
                     + f"; open {len(self.state['open'])}; today ${self.state['realized_today']:+.2f}"
                     + (f"; HALTED" if self.state["halted"] else "") + (f"; skipped: {top}" if top else ""))


async def run(bot, duration_s=None, out=print, started=False):
    if not started:
        for v in bot.v.values():
            await v.start()
    await bot.refresh_cash()
    sc = replace(scfg(), limitless_series=tuple(bot.lim.series), paper_series=())
    bot.stream = Stream(bot.root / "stream", sc=sc, log=out, record=False, on_opp=bot.on_opp)
    hk = asyncio.create_task(bot.housekeeping())
    try:
        await bot.stream.run(duration_s)
    finally:
        hk.cancel()
        if bot.claim_task and not bot.claim_task.done():
            await asyncio.wait({bot.claim_task}, timeout=30)
        if bot.tasks:
            await asyncio.wait(bot.tasks, timeout=30)
        for v in bot.v.values():
            await v.close()
        bot._save()


async def preflight(venues, out=print):
    """Live mode only: refuse to start unless both venues are usable from here."""
    from kbt.xvenue.live.check import geoblock
    g = geoblock()
    if "error" in g or g.get("blocked") is not False:
        return f"Polymarket location check did not pass ({g})"
    pm, lm = venues["polymarket"], venues["limitless"]
    if await pm.closed_only():
        return "Polymarket account is in closed-only mode"
    prof = await lm.profile()
    if prof.get("tradeWalletOption") != "eoa":
        return f"Limitless trading mode is {prof.get('tradeWalletOption')!r}; orders from code need 'eoa'"
    if str(prof.get("account", "")).lower() != lm.address.lower():
        return "LIMITLESS_PRIVATE_KEY is not the Limitless account's wallet"
    return None


def main(argv=None):
    d = Limits()
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--live", action="store_true", help="send real orders (default: dry run)")
    ap.add_argument("--yes", action="store_true", help="skip typing LIVE (for scripted starts)")
    ap.add_argument("--duration", type=float, help="seconds to run (default: until Ctrl+C)")
    ap.add_argument("--max-trade", type=float, default=d.max_trade_usd, help="dollars per trade, both legs")
    ap.add_argument("--max-open", type=int, default=d.max_open)
    ap.add_argument("--max-daily-loss", type=float, default=d.max_daily_loss)
    ap.add_argument("--min-edge", type=float, default=d.min_edge)
    ap.add_argument("--min-profit", type=float, default=d.min_profit)
    ap.add_argument("--min-s-to-close", type=float, default=d.min_s_to_close,
                    help="no new trade this close to the market's end (seconds)")
    ap.add_argument("--limitless-first", action="store_true",
                    help="buy on Limitless first, then Polymarket for its fill (default: both at once)")
    ap.add_argument("--hedge-slip", type=float, default=d.hedge_slip,
                    help="how much over plan the Polymarket leg may pay to match the Limitless fill")
    ap.add_argument("--dry-cash", type=float, default=50.0, help="dry run: simulated dollars per venue")
    ap.add_argument("--clear-halt", action="store_true", help="clear a halt after checking positions by hand")
    a = ap.parse_args(argv)
    lim = replace(d, max_trade_usd=a.max_trade, max_open=a.max_open, max_daily_loss=a.max_daily_loss,
                  min_edge=a.min_edge, min_profit=a.min_profit, hedge_slip=a.hedge_slip, together=not a.limitless_first,
                  min_s_to_close=a.min_s_to_close)
    if a.live:
        from kbt.xvenue.live.creds import load_trade_credentials
        from kbt.xvenue.live.venues import LimitlessVenue, PolymarketVenue
        creds = load_trade_credentials()
        venues = {"polymarket": PolymarketVenue(creds), "limitless": LimitlessVenue(creds)}

        async def go():
            for v in venues.values():
                await v.start()
            why = await preflight(venues)
            if why:
                for v in venues.values():
                    await v.close()
                raise SystemExit(f"not starting: {why}")
            print(f"LIVE: up to ${lim.max_trade_usd:g} per trade, {lim.max_open} open, stop after "
                  f"${lim.max_daily_loss:g} lost today. Series: {', '.join(lim.series)}.")
            if not a.yes and input("Type LIVE to send real orders: ").strip() != "LIVE":
                raise SystemExit("not started")
            await run(Bot(venues, lim, live=True, clear_halt=a.clear_halt), a.duration, started=True)
    else:
        venues = {n: DryVenue(n, a.dry_cash) for n in ("polymarket", "limitless")}

        async def go():
            print(f"DRY RUN: no orders. Up to ${lim.max_trade_usd:g} per trade, {lim.max_open} open.")
            await run(Bot(venues, lim, live=False, clear_halt=a.clear_halt), a.duration)
    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
