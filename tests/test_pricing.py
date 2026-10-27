import numpy as np
import pytest
from scipy import stats

from kbt.model import implied
from kbt.model.pricing import (avg_variance_factor, dp_dsigma, fair_yes, mean_var, window_grid_ms,
                               window_samples, _window_moments)

CLOSE = 1_800_000_000_000          # a quarter hour, ms
S0 = 100_000.0
SIG = 1.26e-4                      # ~71 % annualized, per sqrt(s)


def t_at(tau):
    return CLOSE - int(round(tau * 1000))


def observed(tau, S=S0):
    """settle_n and settle_sum when every tick so far printed at S (ticks at T-60 .. T-1)."""
    grid = window_grid_ms(CLOSE)
    n = int((grid <= t_at(tau)).sum())
    return n, n * S


# ---------------------------------------------------------------- window geometry

def test_window_grid_is_official_rule():
    g = window_grid_ms(CLOSE)
    assert len(g) == 60 and g[0] == CLOSE - 60_000 and g[-1] == CLOSE - 1_000


@pytest.mark.parametrize("tau", [900, 300.37, 61, 60, 59.5, 30, 5.2, 1.4, 1, 0.3])
def test_closed_form_matches_explicit_offsets(tau):
    n, _ = observed(tau)
    u = window_samples(t_at(tau), CLOSE, n)
    assert len(u) == 60 - n and np.all(u > 0)
    m, vu, su = _window_moments(t_at(tau), CLOSE, n, 60, -1)
    assert m == 60 - n
    brute = sum(min(a, b) for a in u for b in u)
    assert vu == pytest.approx(brute, rel=1e-12, abs=1e-9)
    assert vu == pytest.approx(avg_variance_factor(u), rel=1e-12, abs=1e-9)
    assert su == pytest.approx(u.sum(), rel=1e-12, abs=1e-9)


def test_pending_ticks_get_zero_offset():
    # at T-30.0 the ticks up to T-30 are due, but only 25 have arrived: 5 are pending
    u = window_samples(t_at(30), CLOSE, settle_n=25)
    assert len(u) == 35 and np.all(u[:6] == 0) and u[6] == 1.0
    m, vu, su = _window_moments(t_at(30), CLOSE, 25, 60, -1)
    assert vu == pytest.approx(avg_variance_factor(u)) and su == pytest.approx(u.sum())


def test_tau_eff_before_window():
    # Var[A] = sigma^2 S^2 tau_eff, tau_eff = tau - 60 + 60*59*119/6/3600 (~ tau - 40.5) for T-60 .. T-1
    for tau in (900, 300, 60):
        _, v1, _ = mean_var(S0, S0, t_at(tau), CLOSE, SIG, sigma_settle=0)
        assert v1 / S0 ** 2 == pytest.approx(tau - 60 + 70210 / 3600)


# ---------------------------------------------------------------- 1. limits

def test_limits():
    t = t_at(300)
    assert fair_yes(S0 * 1.05, S0, t, CLOSE, SIG) == pytest.approx(1.0)
    assert fair_yes(S0 * 0.95, S0, t, CLOSE, SIG) == pytest.approx(0.0, abs=1e-12)
    assert fair_yes(S0, S0, t, CLOSE, SIG) == pytest.approx(0.5, abs=1e-12)
    assert fair_yes(S0, S0, t, CLOSE, SIG, cdf="t", nu=4) == pytest.approx(0.5, abs=1e-12)


# ---------------------------------------------------------------- 2. monotonicity

def test_monotone_in_S_and_toward_half_in_sigma():
    t = t_at(300)
    S = S0 + np.linspace(-300, 300, 61)
    for cdf, nu in (("normal", None), ("t", 5)):
        p = fair_yes(S, S0, t, CLOSE, SIG, cdf=cdf, nu=nu)
        assert np.all(np.diff(p) > 0)
    sig = np.linspace(0.3, 3, 28) * SIG
    for S in (S0 - 80, S0 + 80):
        p = fair_yes(S, S0, t, CLOSE, sig)
        assert np.all(np.diff(np.abs(p - 0.5)) < 0)


def test_dp_dsigma_matches_finite_difference():
    t = t_at(200)
    for cdf, nu in (("normal", None), ("t", 6)):
        for S in (S0 - 50, S0 + 120):
            for n, tau in ((0, 200), (observed(20)[0], 20)):
                tt = t_at(tau)
                ss = n * S0
                h = 1e-9
                fd = (fair_yes(S, S0, tt, CLOSE, SIG + h, ss, n, cdf=cdf, nu=nu)
                      - fair_yes(S, S0, tt, CLOSE, SIG - h, ss, n, cdf=cdf, nu=nu)) / (2 * h)
                assert dp_dsigma(S, S0, tt, CLOSE, SIG, ss, n, cdf=cdf, nu=nu) == pytest.approx(fd, rel=1e-5)
    assert np.sign(dp_dsigma(S0 + 50, S0, t, CLOSE, SIG)) == -1


# ---------------------------------------------------------------- 3. Monte Carlo

def _simulate_A(tau, n_paths, sigma_settle, rng, S=S0, sigma=SIG):
    """Exact settlement average under S_{t+u} = S (1 + sigma W_u) with the real sampling rule."""
    t = t_at(tau)
    n, obs_sum = observed(tau, S)
    u = window_samples(t, CLOSE, n)
    total = np.full(n_paths, obs_sum)
    w = np.zeros(n_paths)
    prev = 0.0
    for uj in u:
        w += rng.standard_normal(n_paths) * np.sqrt(uj - prev)
        prev = uj
        total += S * (1 + sigma * w)
    A = total / 60 + sigma_settle * rng.standard_normal(n_paths)
    return A, t, n, obs_sum


@pytest.mark.parametrize("tau", [900, 300, 61, 60, 59, 30, 5, 1, 300.37, 59.61, 5.42, 1.73])
def test_monte_carlo_matches_fair_yes(tau):
    rng = np.random.default_rng(int(tau * 100))
    sset = 0.5
    N = 400_000
    A, t, n, obs_sum = _simulate_A(tau, N, sset, rng)
    diff0, _, var = mean_var(S0, 0.0, t, CLOSE, SIG, obs_sum, n, sset)
    sd = np.sqrt(var)
    for dist in (-3, -1, -0.3, 0, 0.3, 1, 3):
        K = diff0 - dist * sd                          # S above K by `dist` sds
        p = fair_yes(S0, K, t, CLOSE, SIG, obs_sum, n, sset)
        emp = (A >= K).mean()
        se = np.sqrt(max(p * (1 - p), 1e-6) / N)
        assert abs(emp - p) < 3 * se, (tau, dist, emp, p)


# ---------------------------------------------------------------- 4. implied round trip

def test_implied_round_trip():
    rng = np.random.default_rng(0)
    N = 20_000
    tau = rng.uniform(2, 900, N)
    t = CLOSE - np.round(tau * 1000).astype("int64")
    grid = window_grid_ms(CLOSE)
    n = (grid[None, :] <= t[:, None]).sum(axis=1)
    S = S0 + rng.normal(0, 150, N)
    ssum = n * (S0 + rng.normal(0, 30, N))
    sig = SIG * rng.uniform(0.3, 3, N)
    for cdf, nu in (("normal", None), ("t", 4.5)):
        p = fair_yes(S, S0, t, CLOSE, sig, ssum, n, cdf=cdf, nu=nu)
        s_imp, why = implied.implied_sigma(p, S, S0, t, CLOSE, ssum, n, cdf=cdf, nu=nu)
        ok = why == implied.OK
        assert ok.mean() > 0.3
        assert np.all(np.isnan(s_imp[~ok])) and np.all(np.isfinite(s_imp[ok]))
        np.testing.assert_allclose(s_imp[ok], sig[ok], rtol=1e-9)


def test_implied_reasons():
    t = t_at(300)
    s, r = implied.implied_sigma(0.99, S0 + 200, S0, t, CLOSE)
    assert np.isnan(s) and implied.REASONS[r] == "p_range"
    s, r = implied.implied_sigma(0.7, S0 + 200, S0, t, CLOSE, spread=0.06)
    assert implied.REASONS[r] == "spread"
    s, r = implied.implied_sigma(0.55, S0 + 20, S0, t, CLOSE)
    assert implied.REASONS[r] == "near_half"
    s, r = implied.implied_sigma(0.3, S0 + 50, S0, t, CLOSE)
    assert implied.REASONS[r] == "sign_mismatch"
    s, r = implied.implied_sigma(0.8, S0 + 1, S0, t_at(0.5), CLOSE, 60 * (S0 + 1), 60)
    assert implied.REASONS[r] == "no_variance"
    s, r = implied.implied_sigma(0.7, S0 + 0.1, S0, t_at(1.5), CLOSE, 59 * (S0 + 0.1), 59, sigma_settle=0.5)
    assert implied.REASONS[r] == "settle_noise"
    s, r = implied.implied_sigma(0.7, S0 + 100, S0, t, CLOSE)
    assert implied.REASONS[r] == "ok" and s > 0


def test_microprice():
    assert implied.microprice(0.40, 0.44, 100, 300) == pytest.approx(0.41)
    assert implied.microprice(0.40, 0.44, 0, 0) == pytest.approx(0.42)


# ---------------------------------------------------------------- 5. all samples observed

def test_all_observed_depends_only_on_observed_mean():
    t = t_at(0.5)
    K = S0
    for avg in (S0 - 0.3, S0, S0 + 0.004, S0 + 0.3):
        ps = [fair_yes(S, K, t, CLOSE, sig, 60 * avg, 60, sigma_settle=0.01)
              for S in (S0 - 500, S0 + 500) for sig in (SIG, 5 * SIG)]
        assert np.allclose(ps, ps[0], atol=0)
        assert ps[0] == pytest.approx(stats.norm.cdf((avg - K) / 0.01))
    # no settlement noise: a step, ties resolve YES
    assert fair_yes(S0, K, t, CLOSE, SIG, 60 * K, 60, sigma_settle=0) == 1.0
    assert fair_yes(S0, K, t, CLOSE, SIG, 60 * (K - 0.01), 60, sigma_settle=0) == 0.0


def test_broadcasting_shapes():
    S = S0 + np.arange(5.0)[:, None]
    t = np.array([t_at(900), t_at(30), t_at(2)])
    n = np.array([0, 31, 59])
    p = fair_yes(S, S0, t, CLOSE, SIG, n * S0, n)
    assert p.shape == (5, 3) and np.all((p >= 0) & (p <= 1))


def test_model_kwargs_from_config():
    from kbt.config import load_config
    from kbt.model.pricing import model_kwargs
    kw = model_kwargs(load_config())
    assert kw["window_s"] == 60 and kw["end_offset_s"] == -1
    p = fair_yes(S0 + 150, S0, t_at(300), CLOSE, SIG, **kw)
    assert 0.5 < p < 1
    s, r = implied.implied_sigma(p, S0 + 150, S0, t_at(300), CLOSE, **kw)
    assert r == implied.OK and s == pytest.approx(SIG, rel=1e-9)
