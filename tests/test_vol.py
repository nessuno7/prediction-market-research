import numpy as np
import pandas as pd
import pytest

from kbt.model import vol
from kbt.model.pricing import _window_moments

T0 = 1_767_225_600                 # 2026-01-01 00:00 UTC (Thursday)
SIG = 1.2e-4


def synthetic(days=6, sigma=SIG, season=None, seed=0):
    """1-s prices with per-second vol sigma * sqrt(season[slot]) (season: 96 variance factors)."""
    rng = np.random.default_rng(seed)
    n = days * vol.DAY_S
    s = np.full(n, sigma)
    if season is not None:
        slot = (np.arange(n) % vol.DAY_S) // 900
        s = sigma * np.sqrt(season[slot])
    r = s * rng.standard_normal(n)
    return vol.VolHistory.from_values(T0, 80_000 * np.exp(np.cumsum(r)))


def rows_for(h, taus=(600, 300, 120, 60), first_day=1):
    closes = np.arange(T0 + first_day * vol.DAY_S + 900, T0 + h.n_days * vol.DAY_S, 900)
    t = np.concatenate([closes - tau for tau in taus])
    c = np.concatenate([closes for _ in taus])
    tau = np.concatenate([np.full(len(closes), tau) for tau in taus])
    return pd.DataFrame({"t_s": t, "close_s": c, "tau_s": tau})


@pytest.mark.parametrize("tau", [900, 600, 300, 120, 61, 60, 59, 30, 2])
def test_target_weights_match_pricing_variance(tau):
    h = synthetic(days=1)
    close = T0 + 3600
    _, cov, w2, _ = vol.realized_target(h, [close - tau], [close])
    # observed ticks at t: those stamped <= t, i.e. T-60 .. t
    n_obs = int(np.sum(np.arange(close - 60, close) <= close - tau))
    _, vu, _ = _window_moments((close - tau) * 1000, close * 1000, n_obs, 60, -1)
    assert cov[0] == 1.0
    assert w2[0] == pytest.approx(vu / 3600, rel=1e-12)


def test_target_unbiased_on_constant_vol():
    h = synthetic(days=4)
    rows = rows_for(h)
    rv, cov, _, _ = vol.realized_target(h, rows.t_s, rows.close_s)
    assert np.all(cov == 1)
    for tau in (600, 60):
        m = rv[rows.tau_s.to_numpy() == tau].mean()
        assert m == pytest.approx(SIG ** 2, rel=0.05)


def test_target_skips_missing_returns():
    h = synthetic(days=1)
    close = T0 + 7200
    h.r[close - T0 - 300: close - T0 - 200] = np.nan
    _, cov, _, _ = vol.realized_target(h, [close - 600], [close])
    assert 0.6 < cov[0] < 0.9


def test_ewma_and_constant_converge():
    h = synthetic(days=3)
    rows = rows_for(h, first_day=2)
    for f in (vol.Constant(h, 24), vol.EWMA(h, 60), vol.EWMA(h, 5)):
        s = f.forecast(rows)
        assert np.all(np.isfinite(s))
        assert np.median(s) == pytest.approx(SIG, rel=0.05), f.name


def test_forecasters_are_causal():
    h = synthetic(days=5)
    rows = rows_for(h, first_day=2)
    cut = int(rows.t_s.iloc[len(rows) // 3])
    early = rows[rows.t_s <= cut]

    def all_forecasts(hh):
        fs = [vol.Constant(hh, 24), vol.EWMA(hh, 15), vol.EWMA(hh, 15, season="all"),
              vol.EWMA(hh, 15, season="daytype"), vol.HAR(hh, season="all")]
        train = early.assign(rv=SIG ** 2)
        return [f.fit(train).forecast(early) for f in fs]

    before = all_forecasts(h)
    v2 = h.v.copy()
    k = cut - h.t0                  # everything from second `cut` on changes (incl. the return at t)
    v2[k:] = v2[k:] * np.exp(np.cumsum(np.random.default_rng(9).standard_normal(len(v2) - k)) * 5e-4)
    after = all_forecasts(vol.VolHistory.from_values(h.t0, v2))
    for a, b in zip(before, after):
        np.testing.assert_array_equal(a, b)


def test_season_profile_recovered_and_uses_past_days_only():
    pattern = np.ones(96)
    pattern[54:58] = 4.0            # 13:30-14:30 UTC four times the variance
    pattern[:20] = 0.5
    h = synthetic(days=8, season=pattern)
    f = vol.season_profiles(h, n_days=14)
    assert np.all(f[:3] == 1.0)     # fewer than 3 previous days -> flat
    want = pattern / pattern.mean()
    np.testing.assert_allclose(f[7], want, rtol=0.15)
    # changing day 7 itself does not change its own profile
    v2 = h.v.copy()
    v2[7 * vol.DAY_S:] *= np.exp(np.linspace(0, 0.1, len(v2) - 7 * vol.DAY_S))
    f2 = vol.season_profiles(vol.VolHistory.from_values(h.t0, v2), n_days=14)
    np.testing.assert_array_equal(f[7], f2[7])


def test_seasonal_ewma_beats_plain_on_seasonal_data():
    pattern = np.ones(96)
    pattern[54:58] = 6.0
    h = synthetic(days=10, season=pattern, seed=3)
    rows = rows_for(h, first_day=5)
    rows["rv"], *_ = vol.realized_target(h, rows.t_s, rows.close_s)
    q = {}
    for f in (vol.EWMA(h, 60), vol.EWMA(h, 60, season="all")):
        q[f.name] = vol.qlike(rows.rv, f.forecast(rows) ** 2).mean()
    assert q["ewma60*season"] < q["ewma60"]


def test_har_fits_and_forecasts():
    h = synthetic(days=6)
    rows = rows_for(h, first_day=1)
    rows["rv"], *_ = vol.realized_target(h, rows.t_s, rows.close_s)
    f = vol.HAR(h).fit(rows)
    s = f.forecast(rows)
    assert set(f.coef) == {600, 300, 120, 60}
    assert np.nanmedian(s) == pytest.approx(SIG, rel=0.1)


def test_implied_falls_back():
    h = synthetic(days=3)
    rows = rows_for(h, first_day=2).assign(sigma_imp=np.nan)
    rows.loc[rows.index[::2], "sigma_imp"] = 2 * SIG
    f = vol.Implied(h, vol.EWMA(h, 15))
    s = f.forecast(rows)
    assert np.all(s[::2] == 2 * SIG) and np.allclose(s[1::2], SIG, rtol=0.2)


def test_qlike():
    assert vol.qlike(2.0, 2.0) == 0
    assert vol.qlike(1.0, 2.0) > 0 and vol.qlike(2.0, 1.0) > 0
    # under-forecasting is punished more than over-forecasting by the same factor
    assert vol.qlike(2.0, 1.0) > vol.qlike(1.0, 2.0)


def test_rolling_origin_fits_only_on_earlier_days():
    from types import SimpleNamespace
    from kbt.model.vol_eval import run_forecasts

    h = synthetic(days=6)
    rows = rows_for(h, first_day=1)
    rows["rv"], *_ = vol.realized_target(h, rows.t_s, rows.close_s)
    rows["day"] = h.day_of(rows.t_s)

    class Spy(vol.Forecaster):
        name, needs_fit = "spy", True

        def fit(self, train):
            self.max_day = int(train.day.max()) if len(train) else -1
            return self

        def forecast(self, rows):
            assert rows.day.min() > self.max_day
            return np.full(len(rows), SIG)

    cfg = SimpleNamespace(vol=SimpleNamespace(warmup_days=2))
    F, R = run_forecasts([Spy(h)], rows, cfg, log=lambda *a: None)
    assert R.day.min() == rows.day.min() + 2 and np.all(F["spy"] == SIG)
