"""L2 order-book reconstruction from the recorder's snapshot + delta stream.

Kalshi lists bids only: a NO bid at p is a YES ask at 1 - p. Prices are kept as
integer ticks (price / tick_size, tick 0.001 -> 0..1000) so levels never suffer
float-key problems; quantities are float contracts (2 decimals in the feed).

Book time is the delta's ts_ms (matching-engine event time), as a running max in
stream order (0.01% of rows step back by <= 73 ms). Against the ticker channel at
its ts_ms this agrees 99.9% of the time vs 98.4% using sending_ts_ms (2026-10-25).
The state at event time t reaches us at sending_ts_ms + feed latency; the backtest
latency model must add that (see reports/phase1/latency.md, feed `book_event`).

Two implementations of the same rules:
  OrderBook      readable dict-based book for one ticker (tests, live code, walks)
  replay_day()   numba replay of a whole converted day -> book_top.parquet
                 (top levels per 100 ms bin) and book_checks.parquet (book vs the
                 ticker channel at each ticker message)

Sync rules (validated against the recorded stream, see reports/phase1):
  * A snapshot (or snapshot_empty) for a ticker resets that ticker's book: valid.
  * A market subscribed while another is live is merged into the existing sid and
    gets NO snapshot; Kalshi acks with `ok` + market_tickers. If the ack precedes
    the market's open, its book is empty at that moment, so the ack is a sync
    point (book reset to empty, valid). After open, the ticker stays invalid.
  * Order-book seq numbers are per sid. `ok` acks consume a seq on the sid, so the
    seqs listed in control.parquet (matched within ACK_WINDOW_MS, since seqs restart
    on every connection) are skipped when checking continuity. Any other jump
    invalidates every ticker on that sid until its next snapshot.
  * Kalshi also sends in-sequence snapshots mid-stream: snapshot_empty for a market
    merged before open, and snapshot_empty for a market just after it closes. They
    reset that ticker like any snapshot. The recorder only logs empty snapshots since
    2026-10-22; on older days each shows up as exactly one missing seq within
    CLOSE_GRACE_MS after a quarter hour or right after a merge ack, which is accepted.
  * A seq-1 snapshot on a sid <= the largest sid seen means a new connection: all
    tickers not re-synced since are invalid.
  * `unsubscribed` for a sid invalidates its tickers.
  * A level going negative means the book was wrong: invalid until resync.
"""
import argparse
import json
import sys
import time
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from numba import njit

from kbt.config import load_config

NONE = -1
KIND_DELTA, KIND_SNAP, KIND_SNAP_EMPTY, KIND_ADD, KIND_UNSUB = 0, 1, 2, 3, 4
KINDS = {"delta": KIND_DELTA, "snapshot": KIND_SNAP, "snapshot_empty": KIND_SNAP_EMPTY}
QTY_EPS = 1e-6
MAX_SID = 1 << 16
ACK_WINDOW_MS = 10_000
QUARTER_MS = 900_000
CLOSE_GRACE_MS = 2_500


def ticker_close_ms(ticker: str) -> Optional[int]:
    """Close time from a KXBTC15M ticker (US/Eastern wall clock), e.g.
    KXBTC15M-26OCT210100-00 -> 2026-10-21 01:00 ET -> 05:00Z."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        code = ticker.split("-")[1]  # 26OCT210100
        dt = datetime.strptime(code, "%y%b%d%H%M").replace(tzinfo=ZoneInfo("America/New_York"))
    except (IndexError, ValueError):
        return None
    return int(dt.timestamp() * 1000)


# ---------------------------------------------------------------- readable book

class OrderBook:
    """One market's book. Sides are 'yes' and 'no' bids, keyed by integer tick."""

    def __init__(self, ticker: str = "", tick_size: float = 0.001):
        self.ticker = ticker
        self.tick = tick_size
        self.scale = int(round(1 / tick_size))
        self.bids: Dict[str, Dict[int, float]] = {"yes": {}, "no": {}}
        self.valid = False

    def _t(self, price) -> int:
        return int(round(float(price) * self.scale))

    def reset_empty(self):
        self.bids = {"yes": {}, "no": {}}
        self.valid = True

    def apply_snapshot(self, levels):
        """levels: iterable of (side, price, qty). Replaces the book."""
        self.reset_empty()
        for side, price, qty in levels:
            if qty > QTY_EPS:
                k = self._t(price)
                self.bids[side][k] = self.bids[side].get(k, 0.0) + float(qty)

    def apply_delta(self, side, price, qty):
        """Signed change at one level; levels <= 0 are removed. A level going negative
        means we missed something: the book is marked invalid."""
        k = self._t(price)
        book = self.bids[side]
        v = book.get(k, 0.0) + float(qty)
        if v < -QTY_EPS:
            self.valid = False
        if v > QTY_EPS:
            book[k] = v
        else:
            book.pop(k, None)

    def invalidate(self):
        self.valid = False

    # ---- derived
    def _best(self, side) -> Optional[Tuple[float, float]]:
        b = self.bids[side]
        if not b:
            return None
        k = max(b)
        return k / self.scale, b[k]

    @property
    def best_yes_bid(self):
        return self._best("yes")

    @property
    def best_no_bid(self):
        return self._best("no")

    @property
    def best_yes_ask(self):
        nb = self._best("no")
        return None if nb is None else ((self.scale - self._t(nb[0])) / self.scale, nb[1])

    @property
    def spread(self):
        b, a = self.best_yes_bid, self.best_yes_ask
        return None if b is None or a is None else a[0] - b[0]

    @property
    def mid(self):
        b, a = self.best_yes_bid, self.best_yes_ask
        return None if b is None or a is None else (a[0] + b[0]) / 2

    @property
    def microprice(self):
        """(b * Qa + a * Qb) / (Qa + Qb): leans toward the side with less size."""
        b, a = self.best_yes_bid, self.best_yes_ask
        if b is None or a is None:
            return None
        return (b[0] * a[1] + a[0] * b[1]) / (a[1] + b[1])

    def depth(self, levels=5):
        """{'bids': [(price, qty)...] YES bids high->low, 'asks': [(price, qty)...] YES asks low->high}"""
        yb = sorted(self.bids["yes"].items(), reverse=True)[:levels]
        nb = sorted(self.bids["no"].items(), reverse=True)[:levels]
        return {"bids": [(k / self.scale, q) for k, q in yb],
                "asks": [((self.scale - k) / self.scale, q) for k, q in nb]}

    def walk(self, side, limit_price, qty):
        """Simulate buying `qty` contracts of `side` ('yes' or 'no') up to `limit_price`
        (price of the contract being bought). Buying YES takes NO bids (YES asks);
        buying NO takes YES bids. Returns (filled_qty, avg_price, levels_used)."""
        other = self.bids["no" if side == "yes" else "yes"]
        lim = self._t(limit_price)
        filled, cost, used = 0.0, 0.0, 0
        for k in sorted(other, reverse=True):  # best opposing bid first
            px = self.scale - k  # our price in ticks
            if px > lim or filled >= qty - QTY_EPS:
                break
            take = min(other[k], qty - filled)
            filled += take
            cost += take * px
            used += 1
        if filled <= 0:
            return 0.0, float("nan"), 0
        return filled, cost / filled / self.scale, used


# ---------------------------------------------------------------- numba replay

@njit(cache=True)
def _has_ack(acks, sid, seq, t):
    """acks = [sorted keys (sid << 40 | seq) ..., their times ...]. sid seq numbers restart on
    every connection, so an ack only counts if it is within ACK_WINDOW_MS of the message."""
    n = len(acks) // 2
    key = sid * (1 << 40) + seq
    i = np.searchsorted(acks[:n], key)
    while i < n and acks[i] == key:
        if abs(acks[n + i] - t) <= ACK_WINDOW_MS:
            return True
        i += 1
    return False


@njit(cache=True)
def _rescan(book, tid, side, start):
    k = start
    while k >= 0 and book[tid, side, k] <= 1e-6:
        k -= 1
    return k


@njit(cache=True)
def _invalidate_sid(sid, sid_of, valid, changed):
    for j in range(len(sid_of)):
        if sid_of[j] == sid:
            if valid[j]:
                valid[j] = False
                changed[j] = True
            sid_of[j] = -1


@njit(cache=True)
def _write_row(r, ts, tid, book, best, valid, nupd, levels, scale,
               o_ts, o_tid, o_valid, o_nupd, o_bpx, o_bq, o_apx, o_aq):
    o_ts[r] = ts
    o_tid[r] = tid
    o_valid[r] = valid[tid]
    o_nupd[r] = nupd[tid]
    k = best[tid, 0]
    for lv in range(levels):
        while k >= 0 and book[tid, 0, k] <= 1e-6:
            k -= 1
        if k >= 0:
            o_bpx[r, lv] = k / scale
            o_bq[r, lv] = book[tid, 0, k]
            k -= 1
        else:
            o_bpx[r, lv] = np.nan
            o_bq[r, lv] = 0.0
    k = best[tid, 1]
    for lv in range(levels):
        while k >= 0 and book[tid, 1, k] <= 1e-6:
            k -= 1
        if k >= 0:
            o_apx[r, lv] = (scale - k) / scale
            o_aq[r, lv] = book[tid, 1, k]
            k -= 1
        else:
            o_apx[r, lv] = np.nan
            o_aq[r, lv] = 0.0


@njit(cache=True)
def _replay(t, tid, kind, side, pidx, qty, sid, seq, open_ms,
            book, best, valid, sid_of, changed, nupd, last_seq, sc, ack_keys,
            bin_ms, levels, scale,
            o_ts, o_tid, o_valid, o_nupd, o_bpx, o_bq, o_apx, o_aq,
            q_t, q_tid, q_out, q_valid, final):
    """Replay one chunk of events. Scalar state in sc:
    0 cur_bin, 1 max_sid, 2 snap_sid, 3 snap_seq, 4 snap_tid, 5 q_pos, 6 n_out, 7 neg_events, 8 gaps,
    9 reconnects, 10 implicit_syncs, 11 running max of event time (set by the caller)"""
    n = len(t)
    nt = book.shape[0]
    r = sc[6]
    qp = sc[5]
    for i in range(n + (1 if final else 0)):
        last = i == n
        ti = t[i] if not last else np.int64(1) << 62
        b = ((ti + bin_ms - 1) // bin_ms) * bin_ms if not last else np.int64(1) << 62
        # answer queries whose time is before this event
        while qp < len(q_t) and q_t[qp] < ti:
            j = q_tid[qp]
            q_valid[qp] = valid[j]
            kb = best[j, 0]
            ka = best[j, 1]
            q_out[qp, 0] = kb / scale if kb >= 0 else np.nan
            q_out[qp, 1] = book[j, 0, kb] if kb >= 0 else 0.0
            q_out[qp, 2] = (scale - ka) / scale if ka >= 0 else np.nan
            q_out[qp, 3] = book[j, 1, ka] if ka >= 0 else 0.0
            qp += 1
        # flush the finished bin
        if b != sc[0]:
            if sc[0] > 0:
                for j in range(nt):
                    if changed[j]:
                        _write_row(r, sc[0], j, book, best, valid, nupd, levels, scale,
                                   o_ts, o_tid, o_valid, o_nupd, o_bpx, o_bq, o_apx, o_aq)
                        r += 1
                        changed[j] = False
                        nupd[j] = 0
            sc[0] = b
        if last:
            break

        k = kind[i]
        j = tid[i]
        s = sid[i]
        if k == KIND_SNAP or k == KIND_SNAP_EMPTY:
            if s != sc[2] or seq[i] != sc[3] or j != sc[4]:
                # first row of a new snapshot message
                if seq[i] == 1 and s <= sc[1]:
                    # sids restart on a new connection: nothing else is synced any more
                    for jj in range(nt):
                        if valid[jj]:
                            valid[jj] = False
                            changed[jj] = True
                        sid_of[jj] = -1
                    for ss in range(len(last_seq)):
                        last_seq[ss] = -1
                    sc[9] += 1
                if s > sc[1]:
                    sc[1] = s
                book[j, :, :] = 0.0
                best[j, 0] = -1
                best[j, 1] = -1
                valid[j] = True
                sid_of[j] = s
                last_seq[s] = seq[i]
                sc[2] = s
                sc[3] = seq[i]
                sc[4] = j
            if k == KIND_SNAP and qty[i] > 1e-6:
                sd = side[i]
                p = pidx[i]
                book[j, sd, p] += qty[i]
                if p > best[j, sd]:
                    best[j, sd] = p
            changed[j] = True
            nupd[j] += 1
        elif k == KIND_DELTA:
            sc[2] = -1
            prev = last_seq[s]
            if prev >= 0:
                exp = prev + 1
                while _has_ack(ack_keys, s, exp, ti):
                    exp += 1
                # one missing seq right after a close or a merge ack = unlogged empty snapshot
                benign = seq[i] == exp + 1 and (ti % QUARTER_MS < CLOSE_GRACE_MS
                                                or _has_ack(ack_keys, s, exp - 1, ti))
                if seq[i] != exp and not benign:
                    sc[8] += 1
                    _invalidate_sid(s, sid_of, valid, changed)
            last_seq[s] = seq[i]
            if s > sc[1]:
                sc[1] = s
            if valid[j] and sid_of[j] < 0:
                sid_of[j] = s
            sd = side[i]
            p = pidx[i]
            v = book[j, sd, p] + qty[i]
            if v < -1e-6:
                sc[7] += 1
                if valid[j]:
                    valid[j] = False
            if v <= 1e-6:
                v = 0.0
            book[j, sd, p] = v
            if v > 0.0 and p > best[j, sd]:
                best[j, sd] = p
            elif v == 0.0 and p == best[j, sd]:
                best[j, sd] = _rescan(book, j, sd, p)
            changed[j] = True
            nupd[j] += 1
        elif k == KIND_ADD:
            # ticker merged into book sid s by an `ok` ack at time t
            if sid_of[j] != s or not valid[j]:
                if open_ms[j] > 0 and ti < open_ms[j]:
                    book[j, :, :] = 0.0
                    best[j, 0] = -1
                    best[j, 1] = -1
                    valid[j] = True
                    sc[10] += 1
                sid_of[j] = s
                changed[j] = True
        elif k == KIND_UNSUB:
            _invalidate_sid(s, sid_of, valid, changed)
    sc[5] = qp
    sc[6] = r
    return r


class ReplayState:
    """Book state carried across chunks and across consecutive days."""

    def __init__(self, tickers: List[str], scale: int):
        nt = len(tickers)
        self.tickers = list(tickers)
        self.scale = scale
        self.book = np.zeros((nt, 2, scale + 1), dtype=np.float64)
        self.best = np.full((nt, 2), -1, dtype=np.int64)
        self.valid = np.zeros(nt, dtype=np.bool_)
        self.sid_of = np.full(nt, -1, dtype=np.int64)
        self.changed = np.zeros(nt, dtype=np.bool_)
        self.nupd = np.zeros(nt, dtype=np.int64)
        self.last_seq = np.full(MAX_SID, -1, dtype=np.int64)
        self.sc = np.zeros(12, dtype=np.int64)
        self.sc[2] = self.sc[3] = self.sc[4] = -1

    def carry_from(self, prev: "ReplayState"):
        """Continue from the previous day's end state (same connection across midnight)."""
        idx = {t: i for i, t in enumerate(prev.tickers)}
        for i, t in enumerate(self.tickers):
            if t in idx:
                p = idx[t]
                self.book[i] = prev.book[p]
                self.best[i] = prev.best[p]
                self.valid[i] = prev.valid[p]
                self.sid_of[i] = prev.sid_of[p]
        self.last_seq[:] = prev.last_seq
        self.sc[1] = prev.sc[1]

    def save(self, path):
        keep = self.valid | (self.sid_of >= 0)
        np.savez_compressed(path, tickers=np.array(self.tickers, dtype=object)[keep].astype(str),
                            book=self.book[keep], best=self.best[keep], valid=self.valid[keep],
                            sid_of=self.sid_of[keep], last_seq=self.last_seq, sc=self.sc, scale=self.scale)

    @classmethod
    def load(cls, path):
        z = np.load(path, allow_pickle=False)
        st = cls(list(z["tickers"]), int(z["scale"]))
        st.book[:] = z["book"]
        st.best[:] = z["best"]
        st.valid[:] = z["valid"]
        st.sid_of[:] = z["sid_of"]
        st.last_seq[:] = z["last_seq"]
        st.sc[:] = z["sc"]
        return st


def _control_events(ctl: pd.DataFrame, book_sids, tick_index):
    """Control rows -> (t, tid, kind, sid) arrays plus the sorted ack-seq keys."""
    ctl = ctl.dropna(subset=["sid"])
    acks = ctl[ctl["type"].isin(["ok", "unsubscribed"]) & ctl["seq"].notna()]
    keys = (acks["sid"].astype("int64") * (1 << 40) + acks["seq"].astype("int64")).to_numpy(dtype=np.int64)
    times = acks["sending_ts_ms"].fillna(acks["recv_ts_ms"]).astype("int64").to_numpy(dtype=np.int64)
    order = np.argsort(keys, kind="stable")
    ack_keys = np.concatenate([keys[order], times[order]]).astype(np.int64)
    ev = []
    for row in ctl.itertuples(index=False):
        sid = int(row.sid)
        if sid not in book_sids or pd.isna(row.sending_ts_ms):
            continue
        t = int(row.sending_ts_ms)
        if row.type == "ok" and row.market_tickers:
            for tk in row.market_tickers.split(","):
                if tk in tick_index:
                    ev.append((t, tick_index[tk], KIND_ADD, sid))
        elif row.type == "unsubscribed":
            ev.append((t, 0, KIND_UNSUB, sid))
    ev.sort(key=lambda e: e[0])
    a = np.array(ev, dtype=np.int64).reshape(-1, 4)
    return a, ack_keys


def replay_day(day, cfg=None, prev_state: Optional[ReplayState] = None, queries: Optional[pd.DataFrame] = None,
               batch_rows=2_000_000):
    """Replay a converted day. Returns (book_top DataFrame, end ReplayState, query results, stats).

    queries: DataFrame with ts_ms, ticker -> book best bid/ask as of ts_ms (events with t <= ts_ms)."""
    from kbt.io.load import day_dir, load_day

    cfg = cfg or load_config()
    d = day_dir(day, cfg)
    scale = int(round(1 / cfg.market.tick_size))
    levels = cfg.data.book_levels
    bin_ms = cfg.backtest.book_resample_ms

    pf = pq.ParquetFile(d / "book_deltas.parquet")
    head = pd.read_parquet(d / "book_deltas.parquet", columns=["ticker", "sid"])
    tickers = sorted(set(head["ticker"].cat.categories) | (set(prev_state.tickers) if prev_state else set()))
    book_sids = set(int(s) for s in np.unique(head["sid"].to_numpy()))
    del head
    tick_index = {tk: i for i, tk in enumerate(tickers)}
    open_ms = np.array([(ticker_close_ms(tk) or 0) - 15 * 60_000 for tk in tickers], dtype=np.int64)
    open_ms[open_ms < 0] = 0

    st = ReplayState(tickers, scale)
    if prev_state is not None:
        st.carry_from(prev_state)

    ctl_path = d / "control.parquet"
    ctl = load_day(day, "control", cfg=cfg) if ctl_path.exists() else pd.DataFrame(
        columns=["recv_ts_ms", "sending_ts_ms", "type", "sid", "seq", "market_tickers"])
    cev, ack_keys = _control_events(ctl, book_sids, tick_index)

    if queries is not None and len(queries):
        qd = queries[queries["ticker"].astype(str).isin(tick_index)].sort_values("ts_ms", kind="stable")
        q_t = qd["ts_ms"].to_numpy(dtype=np.int64)
        q_tid = qd["ticker"].astype(str).map(tick_index).to_numpy(dtype=np.int64)
    else:
        qd = pd.DataFrame()
        q_t = np.zeros(0, dtype=np.int64)
        q_tid = np.zeros(0, dtype=np.int64)
    q_out = np.full((len(q_t), 4), np.nan)
    q_valid = np.zeros(len(q_t), dtype=np.bool_)

    outs = []
    ci = 0
    batches = list(range(pf.num_row_groups))
    reader = pf.iter_batches(columns=["ts_ms", "ticker", "kind", "side", "price", "qty", "sid", "seq"],
                             batch_size=batch_rows)
    nb = 0
    for batch in reader:
        df = batch.to_pandas()
        nb += 1
        # book clock = delta ts_ms (matching-engine event time), made monotone in stream order;
        # it matches the ticker channel far better than sending_ts_ms (see module doc)
        t = np.maximum.accumulate(np.maximum(df["ts_ms"].to_numpy(dtype=np.int64), st.sc[11]))
        st.sc[11] = t[-1]
        tid = df["ticker"].astype(str).map(tick_index).to_numpy(dtype=np.int64)
        kind = df["kind"].astype(str).map(KINDS).to_numpy(dtype=np.int64)
        side = (df["side"].astype(str) == "no").to_numpy(dtype=np.int64)
        pidx = np.nan_to_num(np.round(df["price"].to_numpy() * scale)).astype(np.int64)
        qty = np.nan_to_num(df["qty"].to_numpy(dtype=np.float64))
        sid = df["sid"].to_numpy(dtype=np.int64)
        seq = df["seq"].to_numpy(dtype=np.int64)
        del df
        # merge control events with t <= last book time of this batch (ties: book rows first)
        tmax = t[-1]
        cj = ci
        while cj < len(cev) and cev[cj, 0] <= tmax:
            cj += 1
        if cj > ci:
            c = cev[ci:cj]
            pos = np.searchsorted(t, c[:, 0], side="right")
            t = np.insert(t, pos, c[:, 0])
            tid = np.insert(tid, pos, c[:, 1])
            kind = np.insert(kind, pos, c[:, 2])
            side = np.insert(side, pos, 0)
            pidx = np.insert(pidx, pos, 0)
            qty = np.insert(qty, pos, 0.0)
            sid = np.insert(sid, pos, c[:, 3])
            seq = np.insert(seq, pos, 0)
            ci = cj
        outs.append(_run(st, t, tid, kind, side, pidx, qty, sid, seq, open_ms, ack_keys, bin_ms, levels,
                         q_t, q_tid, q_out, q_valid, final=False))
    if ci < len(cev):
        c = cev[ci:]
        z = np.zeros(len(c), dtype=np.int64)
        outs.append(_run(st, c[:, 0].copy(), c[:, 1].copy(), c[:, 2].copy(), z, z, z.astype(np.float64),
                         c[:, 3].copy(), z, open_ms, ack_keys, bin_ms, levels, q_t, q_tid, q_out, q_valid,
                         final=False))
    z = np.zeros(0, dtype=np.int64)
    outs.append(_run(st, z, z, z, z, z, z.astype(np.float64), z, z, open_ms, ack_keys, bin_ms, levels,
                     q_t, q_tid, q_out, q_valid, final=True))

    top = pd.concat(outs, ignore_index=True)
    top["ticker"] = pd.Categorical.from_codes(top.pop("tid").to_numpy(), categories=tickers)
    top = top[["ts_ms", "ticker"] + [c for c in top.columns if c not in ("ts_ms", "ticker")]]

    qres = None
    if len(q_t):
        qres = qd.reset_index(drop=True).copy()
        qres["book_valid"] = q_valid
        qres["book_bid"], qres["book_bid_size"] = q_out[:, 0], q_out[:, 1]
        qres["book_ask"], qres["book_ask_size"] = q_out[:, 2], q_out[:, 3]
    stats = {"neg_level_events": int(st.sc[7]), "seq_gaps": int(st.sc[8]), "new_connections": int(st.sc[9]),
             "implicit_empty_syncs": int(st.sc[10]), "rows": int(len(top)), "batches": nb}
    st.sc[6] = 0
    st.sc[5] = 0
    return top, st, qres, stats


def _run(st, t, tid, kind, side, pidx, qty, sid, seq, open_ms, ack_keys, bin_ms, levels,
         q_t, q_tid, q_out, q_valid, final):
    nt = len(st.tickers)
    if len(t):
        bins = (t + bin_ms - 1) // bin_ms
        cap = len(np.unique(bins * nt + tid)) + nt * 4 + 16
    else:
        cap = nt + 16
    o_ts = np.zeros(cap, dtype=np.int64)
    o_tid = np.zeros(cap, dtype=np.int64)
    o_valid = np.zeros(cap, dtype=np.bool_)
    o_nupd = np.zeros(cap, dtype=np.int64)
    o_bpx = np.zeros((cap, levels))
    o_bq = np.zeros((cap, levels))
    o_apx = np.zeros((cap, levels))
    o_aq = np.zeros((cap, levels))
    st.sc[6] = 0
    n = _replay(t, tid, kind, side, pidx, qty, sid, seq, open_ms,
                st.book, st.best, st.valid, st.sid_of, st.changed, st.nupd, st.last_seq, st.sc, ack_keys,
                bin_ms, levels, st.scale,
                o_ts, o_tid, o_valid, o_nupd, o_bpx, o_bq, o_apx, o_aq,
                q_t, q_tid, q_out, q_valid, final)
    cols = {"ts_ms": o_ts[:n], "tid": o_tid[:n], "valid": o_valid[:n], "n_updates": o_nupd[:n]}
    for lv in range(levels):
        cols[f"bid_px_{lv + 1}"] = o_bpx[:n, lv]
        cols[f"bid_qty_{lv + 1}"] = o_bq[:n, lv]
    for lv in range(levels):
        cols[f"ask_px_{lv + 1}"] = o_apx[:n, lv]
        cols[f"ask_qty_{lv + 1}"] = o_aq[:n, lv]
    return pd.DataFrame(cols)


# ---------------------------------------------------------------- day driver

def _prev_day(day):
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def build_book_day(day, cfg=None, log=print):
    """Write book_top.parquet, book_checks.parquet and book_state.npz for one converted day,
    continuing from the previous calendar day's end state when it exists."""
    from kbt.io.load import day_dir, load_day

    cfg = cfg or load_config()
    d = day_dir(day, cfg)
    t0 = time.time()
    prev_path = day_dir(_prev_day(day), cfg) / "book_state.npz"
    prev = ReplayState.load(prev_path) if prev_path.exists() else None
    tk = load_day(day, "ticker", cfg=cfg)
    tk = tk.dropna(subset=["ts_ms"])
    top, st, checks, stats = replay_day(day, cfg, prev_state=prev, queries=tk)
    top.to_parquet(d / "book_top.parquet", index=False, compression="zstd")
    if checks is not None:
        checks.to_parquet(d / "book_checks.parquet", index=False, compression="zstd")
    st.save(d / "book_state.npz")
    stats["seconds"] = round(time.time() - t0, 1)
    stats["carried_from_prev_day"] = prev is not None
    stats.update(book_ticker_agreement(checks))
    (d / "book_stats.json").write_text(json.dumps(stats, indent=1), encoding="utf-8")
    log(f"[book] {day}: {stats}")
    return stats


def book_ticker_agreement(checks: Optional[pd.DataFrame], tol=1e-9) -> dict:
    """Share of ticker messages (with a valid reconstructed book) whose yes_bid and
    yes_ask equal the reconstructed best bid / ask at the message's ts_ms."""
    if checks is None or not len(checks):
        return {"checks": 0}
    # after close Kalshi clears the book (snapshot_empty) while the ticker repeats its last quote
    close = checks["ticker"].astype(str).map(ticker_close_ms).astype("float64")
    c = checks[(checks["ts_ms"] < close).to_numpy()]
    if not len(c):
        return {"checks": 0}
    v = c["book_valid"].to_numpy()
    tb = c["yes_bid"].to_numpy()
    ta = c["yes_ask"].to_numpy()
    bb = np.nan_to_num(c["book_bid"].to_numpy(), nan=0.0)
    ba = np.nan_to_num(c["book_ask"].to_numpy(), nan=1.0)  # empty NO side -> YES ask 1.00
    bid_ok = np.abs(tb - bb) < tol
    ask_ok = np.abs(ta - ba) < tol
    both = bid_ok & ask_ok
    return {"checks": int(len(c)), "checks_valid": int(v.sum()),
            "agree_bid": float(bid_ok[v].mean()) if v.any() else float("nan"),
            "agree_ask": float(ask_ok[v].mean()) if v.any() else float("nan"),
            "agree_both": float(both[v].mean()) if v.any() else float("nan")}


def main(argv=None):
    from kbt.io.load import days

    ap = argparse.ArgumentParser(description="Rebuild book_top.parquet from book_deltas.parquet")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--date")
    g.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config()
    for day in (days(cfg) if args.all else [args.date]):
        build_book_day(day, cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
