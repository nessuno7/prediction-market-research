import numpy as np
import pytest

from kbt.research import stats


def test_log_loss_and_clip():
    assert stats.log_loss(0.5, 1) == pytest.approx(np.log(2))
    assert np.isfinite(stats.log_loss(0.0, 1))           # clipped, not inf
    assert stats.log_loss(0.0, 1) == pytest.approx(-np.log(stats.P_EPS))


def test_reliability_bins():
    r = stats.reliability([0.05, 0.05, 0.95], [0, 1, 1])
    assert list(r.index) == [0, 9] and r.loc[0, "y"] == 0.5 and r.loc[9, "n"] == 1


def test_cluster_bootstrap_wider_than_row_bootstrap():
    rng = np.random.default_rng(0)
    g = np.repeat(np.arange(200), 20)
    x = np.repeat(rng.normal(0, 1, 200), 20) + rng.normal(0, 0.1, 4000)   # strong within-cluster correlation
    m, lo, hi = stats.cluster_bootstrap_mean(x, g, 1000)
    naive = 1.96 * x.std() / np.sqrt(len(x))
    assert lo < m < hi
    assert (hi - lo) / 2 > 3 * naive


def test_logit_cluster_recovers_coefficients():
    rng = np.random.default_rng(1)
    n = 20000
    g = rng.integers(0, 2000, n)
    x = rng.normal(size=n)
    X = np.column_stack([np.ones(n), x])
    y = (rng.random(n) < 1 / (1 + np.exp(-(0.3 + 1.5 * x)))).astype(float)
    b, se, _ = stats.logit_cluster(X, y, g)
    assert b == pytest.approx([0.3, 1.5], abs=4 * se.max())
    assert np.all(se > 0) and np.all(se < 0.1)
