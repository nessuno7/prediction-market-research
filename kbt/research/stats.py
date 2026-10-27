"""Statistics helpers for Phase 4: scores, market-clustered bootstrap, clustered logit."""
import numpy as np
import pandas as pd

P_EPS = 1e-3        # probabilities are clipped to [P_EPS, 1 - P_EPS] before log loss (same for every forecast)


def clip_p(p):
    return np.clip(np.asarray(p, dtype="float64"), P_EPS, 1 - P_EPS)


def log_loss(p, y):
    """Per-row log loss."""
    p, y = clip_p(p), np.asarray(y, dtype="float64")
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def brier(p, y):
    return (np.asarray(p, dtype="float64") - np.asarray(y, dtype="float64")) ** 2


def logit(p):
    p = clip_p(p)
    return np.log(p / (1 - p))


def reliability(p, y, bins=10):
    """DataFrame of mean forecast, outcome rate and count per equal-width probability bin."""
    p, y = np.asarray(p, dtype="float64"), np.asarray(y, dtype="float64")
    b = np.minimum((p * bins).astype(int), bins - 1)
    df = pd.DataFrame({"b": b, "p": p, "y": y}).groupby("b").agg(p=("p", "mean"), y=("y", "mean"), n=("y", "size"))
    return df


def cluster_bootstrap_mean(x, groups, n_boot=2000, seed=0):
    """Mean of x and a percentile 95 % CI, resampling whole groups (markets) with replacement.

    Rows within a market are highly correlated, so resampling rows would understate the error.
    """
    x = np.asarray(x, dtype="float64")
    codes, uniq = pd.factorize(np.asarray(groups))
    s = np.bincount(codes, weights=x)
    n = np.bincount(codes).astype("float64")
    rng = np.random.default_rng(seed)
    G = len(uniq)
    stats = np.empty(n_boot)
    for b in range(n_boot):
        w = np.bincount(rng.integers(0, G, G), minlength=G)
        stats[b] = (w @ s) / (w @ n)
    return x.mean(), np.percentile(stats, 2.5), np.percentile(stats, 97.5)


def logit_cluster(X, y, groups, max_iter=50, tol=1e-10):
    """Logistic regression by Newton/IRLS with cluster-robust (sandwich) standard errors.

    X: (n, k) design (include a constant column yourself). Returns (coef, se, cov).
    The clustered covariance is H^-1 (sum_g s_g s_g') H^-1 with the small-sample factor G/(G-1).
    """
    X, y = np.asarray(X, dtype="float64"), np.asarray(y, dtype="float64")
    b = np.zeros(X.shape[1])
    for _ in range(max_iter):
        eta = X @ b
        mu = 1 / (1 + np.exp(-eta))
        W = mu * (1 - mu)
        H = X.T @ (X * W[:, None])
        step = np.linalg.solve(H, X.T @ (y - mu))
        b += step
        if np.max(np.abs(step)) < tol:
            break
    mu = 1 / (1 + np.exp(-X @ b))
    Hinv = np.linalg.inv(X.T @ (X * (mu * (1 - mu))[:, None]))
    codes, uniq = pd.factorize(np.asarray(groups))
    S = np.zeros((len(uniq), X.shape[1]))
    np.add.at(S, codes, X * (y - mu)[:, None])
    G = len(uniq)
    cov = Hinv @ (S.T @ S) @ Hinv * G / (G - 1)
    return b, np.sqrt(np.diag(cov)), cov
