"""Volatility forecasting for fair_yes (plan §3.3, Phase 3).

All forecasters share one interface and are causal: a forecast at checkpoint time t uses
only 1-s BRTI returns with timestamp < t (whole minutes that ended before t) and, for the
market-implied ones, quotes at or before t.

    h = load_history(cfg)                                  # 1-s BRTI + per-minute RV bins
    f = EWMA(h, half_life_min=15, season="daytype")
    f.fit(train_rows)                                      # rows: DataFrame, see eval_rows()
    sigma = f.forecast(rows)                               # per sqrt(second), log returns

`rows` carry `t_s` (checkpoint, unix s), `close_s`, `tau_s` and, where needed, `rv`
(the realized target) and `sigma_imp`. Variances are per second throughout.
"""
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from numba import njit

from kbt.config import load_config

DAY_S = 86_400
SLOT_MIN = 15
SLOTS = DAY_S // (SLOT_MIN * 60)          # 96 quarter-hour slots per UTC day
MIN_SEC_PER_MIN = 30                       # a minute bin needs this many returns to count


# ---------------------------------------------------------------- 1-s history

def build_brti_1s(cfg=None, log=print):
    """Whole-second CF ticks from data/hist/brti/*.parquet -> data/hist/brti_1s.npz (cached).

    `v[i]` is BRTI at second t0 + i (NaN if missing); t0 is midnight UTC of the first day.
    Rebuilt when any day file is newer than the cache or the set of days changed.
    """
    cfg = cfg or load_config()
    files = sorted((cfg.paths.hist_dir / "brti").glob("*.parquet"))
    if not files:
        raise FileNotFoundError("no data/hist/brti/*.parquet; run python -m kbt.io.hist_fetch --brti")
    out = cfg.paths.hist_dir / "brti_1s.npz"
    stems = np.array([f.stem for f in files])
    if out.exists() and out.stat().st_mtime > max(f.stat().st_mtime for f in files):
        with np.load(out) as z:
            if np.array_equal(z["days"], stems):
                return out
    t0 = int(datetime.strptime(stems[0], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    t1 = int(datetime.strptime(stems[-1], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) + DAY_S
    v = np.full(t1 - t0, np.nan)
    for f in files:
        b = pd.read_parquet(f)
        b = b[b["ts_ms"] % 1000 == 0].drop_duplicates("ts_ms", keep="last")
        idx = b["ts_ms"].to_numpy() // 1000 - t0
        ok = (idx >= 0) & (idx < len(v))
        v[idx[ok]] = b["value"].to_numpy()[ok]
    np.savez(out, t0=t0, v=v, days=stems)
    log(f"[vol] wrote {out}: {len(files)} days, {np.isfinite(v).mean():.4%} seconds present")
    return out


@dataclass
class VolHistory:
    t0: int                 # unix seconds of v[0] (midnight UTC)
    v: np.ndarray           # 1-s BRTI, NaN = missing
    r: np.ndarray           # r[i] = log v[i] - log v[i-1] (return ending at second t0 + i)
    mvar: np.ndarray        # per-second variance in minute m (returns at t0+60m .. t0+60m+59), NaN if thin
    mrv: np.ndarray         # sum of r^2 in minute m
    mcnt: np.ndarray        # returns counted in minute m

    @classmethod
    def from_values(cls, t0, v):
        v = np.asarray(v, dtype="float64")
        n = len(v) // 60 * 60
        v = v[:n]
        r = np.empty(n)
        r[0] = np.nan
        with np.errstate(invalid="ignore"):
            r[1:] = np.diff(np.log(v))
        r2 = (r * r).reshape(-1, 60)
        mcnt = np.isfinite(r2).sum(axis=1)
        mrv = np.nansum(r2, axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            mvar = np.where(mcnt >= MIN_SEC_PER_MIN, mrv / mcnt, np.nan)
        return cls(int(t0), v, r, mvar, mrv, mcnt)

    @property
    def n_days(self):
        return len(self.v) // DAY_S

    def last_minute(self, t_s):
        """Index of the last minute bin that ended strictly before t_s (-1 if none)."""
        return (np.asarray(t_s, dtype="int64") - self.t0) // 60 - 1

    def day_of(self, t_s):
        return (np.asarray(t_s, dtype="int64") - self.t0) // DAY_S

    def target_slot(self, close_s):
        """Quarter-hour slot of the market's last second (the slot the forecast horizon lies in)."""
        return ((np.asarray(close_s, dtype="int64") - 1 - self.t0) % DAY_S) // (SLOT_MIN * 60)

    def weekend(self):
        """bool per day index."""
        dow = (np.arange(self.n_days) + datetime.fromtimestamp(self.t0, timezone.utc).weekday()) % 7
        return dow >= 5


def load_history(cfg=None):
    cfg = cfg or load_config()
    with np.load(build_brti_1s(cfg)) as z:
        return VolHistory.from_values(int(z["t0"]), z["v"])


# ---------------------------------------------------------------- realized target

@njit(cache=True)
def _weighted_rv(r, t_idx, last_idx, window):
    n = len(t_idx)
    rv = np.full(n, np.nan)
    cov = np.zeros(n)
    w2s = np.zeros(n)
    w4s = np.zeros(n)
    for i in range(n):
        num = 0.0
        den = 0.0
        den_all = 0.0
        w4 = 0.0
        for s in range(t_idx[i] + 1, last_idx[i] + 1):
            k = last_idx[i] - s + 1
            w = (k if k < window else window) / window
            w2 = w * w
            den_all += w2
            x = r[s]
            if x == x:
                num += w2 * x * x
                den += w2
                w4 += w2 * w2
        if den_all > 0:
            cov[i] = den / den_all
            w2s[i] = den
            w4s[i] = w4
            if den > 0:
                rv[i] = num / den
    return rv, cov, w2s, w4s


def realized_target(h, t_s, close_s, window_s=60, end_offset_s=-1):
    """Realized per-second variance over the market's remaining window, weighted like Var[A].

    A - E_t[A] = sum_s w_s r_s S with w_s = (#window ticks at or after s) / window_s for the
    returns s in (t, last tick], so the target is sum w_s^2 r_s^2 / sum w_s^2 and its expectation
    is sigma^2. Returns (rv, coverage, sum w^2, sum w^4); missing returns drop out with their weight.
    """
    t_idx = np.asarray(t_s, dtype="int64") - h.t0
    last_idx = np.asarray(close_s, dtype="int64") + end_offset_s - h.t0
    if np.any(t_idx < 0) or np.any(last_idx >= len(h.r)):
        raise ValueError("checkpoint outside the loaded history")
    return _weighted_rv(h.r, t_idx, last_idx, window_s)


# ---------------------------------------------------------------- seasonality

def slot_variance(h):
    """Per-second variance by (day, quarter-hour slot); NaN where under half the returns exist."""
    nd = h.n_days
    rv = h.mrv[: nd * SLOTS * SLOT_MIN].reshape(nd, SLOTS, SLOT_MIN).sum(axis=2)
    cnt = h.mcnt[: nd * SLOTS * SLOT_MIN].reshape(nd, SLOTS, SLOT_MIN).sum(axis=2)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(cnt >= SLOT_MIN * MIN_SEC_PER_MIN, rv / cnt, np.nan)


def season_profiles(h, n_days=14, by_daytype=False, min_days=3):
    """f[d, slot]: median slot variance over the n_days days before d (same weekday/weekend type
    if by_daytype), normalized to mean 1 over the day. Uses only days < d. Ones when too few days."""
    sv = slot_variance(h)
    wk = h.weekend()
    f = np.ones_like(sv)
    for d in range(h.n_days):
        prev = np.arange(d)
        if by_daytype:
            prev = prev[wk[prev] == wk[d]]
        prev = prev[np.isfinite(sv[prev]).sum(axis=1) >= SLOTS // 2][-n_days:]
        if len(prev) < min_days:
            continue
        med = np.nanmedian(sv[prev], axis=0)
        med = np.where(np.isfinite(med), med, np.nanmedian(med))
        f[d] = med / med.mean()
    return f


def minute_season(h, f):
    """Seasonal factor of each minute bin (from its own day's profile)."""
    nm = len(h.mvar)
    m = np.arange(nm)
    day = np.minimum(m * 60 // DAY_S, len(f) - 1)
    slot = (m % (DAY_S // 60)) // SLOT_MIN
    return f[day, slot]


# ---------------------------------------------------------------- forecasters

@njit(cache=True)
def _ewma(x, lam):
    out = np.empty_like(x)
    v = np.nan
    for i in range(len(x)):
        xi = x[i]
        if xi == xi:
            v = xi if v != v else lam * v + (1.0 - lam) * xi
        out[i] = v
    return out


def trailing_var(h, minutes):
    """Per-second variance over the `minutes` minute bins ending at each bin (NaN if < half present)."""
    c_rv = np.concatenate([[0.0], np.cumsum(h.mrv)])
    c_n = np.concatenate([[0], np.cumsum(h.mcnt)])
    hi = np.arange(1, len(h.mrv) + 1)
    lo = np.maximum(hi - minutes, 0)
    n = c_n[hi] - c_n[lo]
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(n >= minutes * MIN_SEC_PER_MIN, (c_rv[hi] - c_rv[lo]) / n, np.nan)


class Forecaster:
    """fit(train_rows) -> self; forecast(rows) -> sigma per sqrt(s). Stateless ones ignore fit."""
    name = "base"
    needs_fit = False
    uses_market = False         # True if it reads market quotes (then it can't be the model in "model vs market")

    def __init__(self, h):
        self.h = h

    def fit(self, train):
        return self

    def forecast(self, rows):
        raise NotImplementedError

    def _at(self, state, rows):
        m = self.h.last_minute(rows["t_s"].to_numpy())
        ok = m >= 0
        out = np.full(len(m), np.nan)
        out[ok] = state[m[ok]]
        return out


class Constant(Forecaster):
    def __init__(self, h, lookback_h=24):
        super().__init__(h)
        self.name = f"const{lookback_h:g}h"
        self.state = trailing_var(h, int(lookback_h * 60))

    def forecast(self, rows):
        return np.sqrt(self._at(self.state, rows))


class EWMA(Forecaster):
    """EWMA of per-minute variance; with season, of deseasonalized variance times the target slot's factor."""

    def __init__(self, h, half_life_min, season=None, season_days=14):
        super().__init__(h)
        self.name = f"ewma{half_life_min:g}" + {None: "", "all": "*season", "daytype": "*season_wk"}[season]
        lam = 0.5 ** (1.0 / half_life_min)
        self.f = None
        x = h.mvar
        if season is not None:
            self.f = season_profiles(h, season_days, by_daytype=(season == "daytype"))
            x = x / minute_season(h, self.f)
        self.state = _ewma(x, lam)

    def forecast(self, rows):
        v = self._at(self.state, rows)
        if self.f is not None:
            v = v * season_factor(self.h, self.f, rows)
        return np.sqrt(v)


def season_factor(h, f, rows):
    close = rows["close_s"].to_numpy()
    day = np.clip(h.day_of(close - 1), 0, len(f) - 1)
    return f[day, h.target_slot(close)]


class HAR(Forecaster):
    """log RV_target = a + sum_k b_k log RV_{window_k} (+ c log season), OLS per checkpoint tau.

    Forecast exp(fit + s^2/2) (lognormal mean, s = residual std), since QLIKE is minimized by E[RV].
    """
    needs_fit = True

    def __init__(self, h, windows_min=(5, 30, 240), season=None, season_days=14):
        super().__init__(h)
        self.name = "HAR" + {None: "", "all": "+season", "daytype": "+season_wk"}[season]
        self.states = [trailing_var(h, w) for w in windows_min]
        self.f = season_profiles(h, season_days, by_daytype=(season == "daytype")) if season else None
        self.coef = {}

    def _X(self, rows):
        cols = [np.log(self._at(s, rows)) for s in self.states]
        if self.f is not None:
            cols.append(np.log(season_factor(self.h, self.f, rows)))
        return np.column_stack([np.ones(len(rows))] + cols)

    def fit(self, train):
        X, y = self._X(train), np.log(train["rv"].to_numpy())
        tau = train["tau_s"].to_numpy()
        self.coef = {}
        for t in np.unique(tau):
            ok = (tau == t) & np.isfinite(X).all(axis=1) & np.isfinite(y)
            if ok.sum() < 5 * X.shape[1]:
                continue
            b, *_ = np.linalg.lstsq(X[ok], y[ok], rcond=None)
            s2 = np.var(y[ok] - X[ok] @ b)
            self.coef[t] = (b, s2)
        return self

    def forecast(self, rows):
        """Rows whose tau was not fitted use the coefficients of the nearest fitted tau."""
        X = self._X(rows)
        tau = rows["tau_s"].to_numpy()
        out = np.full(len(rows), np.nan)
        if not self.coef:
            return out
        keys = np.array(sorted(self.coef))
        near = keys[np.abs(tau[:, None] - keys[None, :]).argmin(axis=1)]
        for t, (b, s2) in self.coef.items():
            sel = near == t
            out[sel] = np.exp(0.5 * (X[sel] @ b + 0.5 * s2))
        return out


class Implied(Forecaster):
    """Market-implied sigma (`sigma_imp` column); falls back to `fallback` where it is NaN."""
    uses_market = True

    def __init__(self, h, fallback):
        super().__init__(h)
        self.fallback = fallback
        self.needs_fit = fallback.needs_fit
        self.name = f"implied|{fallback.name}"

    def fit(self, train):
        self.fallback.fit(train)
        return self

    def forecast(self, rows):
        s = rows["sigma_imp"].to_numpy()
        return np.where(np.isfinite(s), s, self.fallback.forecast(rows))


class Blend(Forecaster):
    """log RV = a + b log base^2 + c log imp^2 per tau where sigma_imp exists; else the base forecast."""
    needs_fit = True
    uses_market = True

    def __init__(self, h, base):
        super().__init__(h)
        self.base = base
        self.name = f"blend({base.name}, implied)"
        self.coef = {}

    def _X(self, rows, base_sigma):
        return np.column_stack([np.ones(len(rows)), 2 * np.log(base_sigma),
                                2 * np.log(rows["sigma_imp"].to_numpy())])

    def fit(self, train):
        if self.base.needs_fit:
            self.base.fit(train)
        X = self._X(train, self.base.forecast(train))
        y = np.log(train["rv"].to_numpy())
        tau = train["tau_s"].to_numpy()
        self.coef = {}
        for t in np.unique(tau):
            ok = (tau == t) & np.isfinite(X).all(axis=1) & np.isfinite(y)
            if ok.sum() < 50:
                continue
            b, *_ = np.linalg.lstsq(X[ok], y[ok], rcond=None)
            self.coef[t] = (b, np.var(y[ok] - X[ok] @ b))
        return self

    def forecast(self, rows):
        base = self.base.forecast(rows)
        X = self._X(rows, base)
        tau = rows["tau_s"].to_numpy()
        out = base.copy()
        for t, (b, s2) in self.coef.items():
            sel = (tau == t) & np.isfinite(X).all(axis=1)
            out[sel] = np.exp(0.5 * (X[sel] @ b + 0.5 * s2))
        return out


# ---------------------------------------------------------------- loss

def qlike(rv, var_hat):
    """QLIKE = RV/v - ln(RV/v) - 1 (0 when perfect; robust to noisy RV)."""
    x = np.asarray(rv) / np.asarray(var_hat)
    return x - np.log(x) - 1
