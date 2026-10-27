"""Fair value of a KXBTC15M YES contract under the 60-second averaging window (plan §3.1).

Settlement value A is the mean of the `window_s` one-second BRTI ticks stamped
T + end_offset_s - (window_s - 1) ... T + end_offset_s, i.e. T-60 .. T-1 with the config
defaults (verified in Phase 1, see config.yaml). YES iff A >= K.

At exchange time t, `settle_n` of those ticks are observed (sum `settle_sum`) and
m = window_s - settle_n are still to come at offsets u_1 < ... < u_m seconds from t.
With S_{t+u} ~ S_t (1 + mu u + sigma W_u):

    E[A]   = (settle_sum + m S_t + S_t mu sum(u)) / window_s
    Var[A] = (S_t sigma)^2 / window_s^2 * sum_{j,k} min(u_j, u_k) + sigma_settle^2
    p      = F((E[A] - K) / sqrt(Var[A]))           F = normal or unit-variance Student-t CDF

`settle_sum`/`settle_n` must come from the 1-s ticks of the *official* window. The
recorder's streamed `settle_avg` uses T-59 .. T and is not the settlement value.

Everything is vectorized: scalars and numpy arrays broadcast together.
"""
import numpy as np
from scipy import stats

WINDOW_S = 60          # config market.window_s
END_OFFSET_S = -1      # config market.settle_end_offset_s


def model_kwargs(cfg):
    """Keyword arguments for fair_yes / dp_dsigma / implied_sigma from config.yaml."""
    return {"sigma_settle": cfg.model.sigma_settle, "drift": cfg.model.drift, "cdf": cfg.model.cdf,
            "nu": cfg.model.nu, "window_s": cfg.market.window_s, "end_offset_s": cfg.market.settle_end_offset_s}


def window_grid_ms(close_ms, window_s=WINDOW_S, end_offset_s=END_OFFSET_S):
    """Tick times (ms) of the settlement window, shape (..., window_s)."""
    offs = (np.arange(-(window_s - 1), 1) + end_offset_s) * 1000
    return np.asarray(close_ms, dtype="int64")[..., None] + offs


def window_samples(t_ms, close_ms, settle_n=0, window_s=WINDOW_S, end_offset_s=END_OFFSET_S):
    """Offsets u (seconds from t_ms, ascending) of the m = window_s - settle_n samples still to come.

    The unobserved samples are the last m ticks of the window. A tick whose time is already
    <= t_ms but has not arrived yet (feed latency) gets offset 0: its value is fixed but unknown,
    and S_t is the best guess for it. Scalar inputs only; `fair_yes` uses the closed form.
    """
    m = window_s - int(settle_n)
    if m <= 0:
        return np.zeros(0)
    grid = window_grid_ms(int(close_ms), window_s, end_offset_s)
    return np.maximum(grid[-m:] - int(t_ms), 0) / 1000.0


def avg_variance_factor(u):
    """sum_{j,k} min(u_j, u_k) = sum_j u_j (2(m-j)+1) for ascending offsets u (last axis)."""
    u = np.sort(np.asarray(u, dtype="float64"), axis=-1)
    m = u.shape[-1]
    w = 2 * (m - np.arange(1, m + 1)) + 1
    return (u * w).sum(axis=-1)


def _window_moments(t_ms, close_ms, settle_n, window_s, end_offset_s):
    """Closed form of (m, sum min(u_j,u_k), sum u_j) for the evenly spaced 1-s window.

    The remaining offsets are max(d + k, 0), k = 0..m-1, where d is the offset of the first
    unobserved tick. With c = 2m - 1 - 2k the weight of the k-th sample, summing over the
    k >= k0 whose offset is positive:
        sum (d + k) c = d (2m-1) S0 - 2 d S1 + (2m-1) S1 - 2 S2,   S_p = sum_{k=k0}^{m-1} k^p
    """
    t = np.asarray(t_ms, dtype="float64")
    close = np.asarray(close_ms, dtype="float64")
    m = np.clip(window_s - np.asarray(settle_n, dtype="float64"), 0, window_s)
    last = close + end_offset_s * 1000.0
    d = (last - t) / 1000.0 - (m - 1)            # offset of the first unobserved tick
    k0 = np.clip(np.ceil(-d), 0, m)              # first k with d + k > 0

    def psum(p, n):                              # sum_{k=0}^{n-1} k^p
        if p == 0:
            return n
        if p == 1:
            return n * (n - 1) / 2
        return (n - 1) * n * (2 * n - 1) / 6

    s0 = psum(0, m) - psum(0, k0)
    s1 = psum(1, m) - psum(1, k0)
    s2 = psum(2, m) - psum(2, k0)
    c = 2 * m - 1
    vu = d * c * s0 - 2 * d * s1 + c * s1 - 2 * s2
    su = d * s0 + s1
    return m, np.maximum(vu, 0.0), np.maximum(su, 0.0)


def _cdf(z, cdf, nu):
    if cdf == "normal":
        return stats.norm.cdf(z)
    if cdf == "t":
        k = np.sqrt(nu / (nu - 2.0))             # unit-variance Student-t
        return stats.t.cdf(z * k, nu)
    raise ValueError(f"cdf must be 'normal' or 't', got {cdf!r}")


def _pdf(z, cdf, nu):
    if cdf == "normal":
        return stats.norm.pdf(z)
    k = np.sqrt(nu / (nu - 2.0))
    return stats.t.pdf(z * k, nu) * k


def _ppf(p, cdf, nu):
    if cdf == "normal":
        return stats.norm.ppf(p)
    k = np.sqrt(nu / (nu - 2.0))
    return stats.t.ppf(p, nu) / k


def _check_nu(cdf, nu):
    if cdf == "t" and (nu is None or nu <= 2):
        raise ValueError("cdf='t' needs nu > 2 (unit-variance scaling)")


def mean_var(S, K, t_ms, close_ms, sigma, settle_sum=0.0, settle_n=0, sigma_settle=0.005, drift=0.0,
             window_s=WINDOW_S, end_offset_s=END_OFFSET_S):
    """(E[A] - K, V1, Var[A]) with Var[A] = sigma^2 V1 + sigma_settle^2."""
    S = np.asarray(S, dtype="float64")
    m, vu, su = _window_moments(t_ms, close_ms, settle_n, window_s, end_offset_s)
    ea = (np.asarray(settle_sum, dtype="float64") + m * S + S * drift * su) / window_s
    v1 = S * S * vu / window_s ** 2
    var = np.asarray(sigma, dtype="float64") ** 2 * v1 + sigma_settle ** 2
    return ea - np.asarray(K, dtype="float64"), v1, var


def fair_yes(S, K, t_ms, close_ms, sigma, settle_sum=0.0, settle_n=0, sigma_settle=0.005, drift=0.0,
             cdf="normal", nu=None, window_s=WINDOW_S, end_offset_s=END_OFFSET_S):
    """P(A >= K). sigma is per sqrt(second) of log returns; drift is per second.

    With no variance left (all samples observed and sigma_settle = 0) this is the step
    1{E[A] >= K}: ties resolve YES.
    """
    _check_nu(cdf, nu)
    diff, _, var = mean_var(S, K, t_ms, close_ms, sigma, settle_sum, settle_n, sigma_settle, drift,
                            window_s, end_offset_s)
    sd = np.sqrt(var)
    with np.errstate(divide="ignore", invalid="ignore"):
        p = _cdf(diff / sd, cdf, nu)
    p = np.where(sd > 0, p, (diff >= 0).astype("float64"))
    return p if p.ndim else float(p)


def dp_dsigma(S, K, t_ms, close_ms, sigma, settle_sum=0.0, settle_n=0, sigma_settle=0.005, drift=0.0,
              cdf="normal", nu=None, window_s=WINDOW_S, end_offset_s=END_OFFSET_S):
    """dp/dsigma = f(z) dz/dsigma, dz/dsigma = -(E[A]-K) sigma V1 / Var^1.5 (plan §3.6)."""
    _check_nu(cdf, nu)
    diff, v1, var = mean_var(S, K, t_ms, close_ms, sigma, settle_sum, settle_n, sigma_settle, drift,
                             window_s, end_offset_s)
    with np.errstate(divide="ignore", invalid="ignore"):
        z = diff / np.sqrt(var)
        g = _pdf(z, cdf, nu) * (-diff * np.asarray(sigma, dtype="float64") * v1 / var ** 1.5)
    g = np.where(var > 0, g, 0.0)
    return g if g.ndim else float(g)
