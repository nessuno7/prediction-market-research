# Phase 2: pricing model

`kbt/model/pricing.py` (`fair_yes`, `dp_dsigma`, `window_samples`, `avg_variance_factor`) and `kbt/model/implied.py` (`implied_sigma`, `microprice`).

## Settlement window used

The model averages the 60 one-second BRTI ticks stamped **T−60 … T−1** (Phase 1: this reproduces `expiration_value` to the cent), not the plan's T−59 … T. Consequences:

- Before the window, Var[A] = (Sσ)²·τ_eff with **τ_eff = τ − 60 + 70210/3600 ≈ τ − 40.5 s** (the plan's τ − 39.5 was for T−59 … T).
- The observed part must be summed from the 1-s ticks of this window. The recorder's streamed `settle_avg`/`settle_n` cover T−59 … T and must **not** be passed as `settle_sum`/`settle_n`.
- At τ < 1 s every tick is known, and the price is a step at K (ties → YES), softened only by `sigma_settle` = $0.005 (cent rounding). The plan's $0.35 was the window offset, now removed.
- Ticks that are due (time ≤ t) but not yet received get offset 0 and value S_t.

## Fair curves

![fair curves](fair_curves.png)

σ = 71% annualized (1.264e-04 /√s), S ≈ $80,004. Inside the window the ticks observed so far are set to the strike K, so only the current spot moves along the x axis. Right: std of the settlement average vs the naive spot-at-close std; inside the window it collapses to σ_settle as ticks lock in.

| τ (s) | ticks observed | std of A ($) | P(YES) at S−K = +$50 | at +$200 |
|---|---|---|---|---|
| 900 | 0 | 296.55 | 0.567 | 0.749 |
| 300 | 0 | 162.94 | 0.620 | 0.890 |
| 60 | 1 | 44.67 | 0.864 | 1.000 |
| 30 | 31 | 15.59 | 0.939 | 1.000 |
| 5 | 56 | 0.92 | 1.000 | 1.000 |

## Tests (`tests/test_pricing.py`)

| plan test | how | result |
|---|---|---|
| 1. limits | S ≫ K → 1, S ≪ K → 0, S = K, n = 0 → 0.5 (normal and t) | pass |
| 2. monotone | increasing in S; with S ≠ K, \|p − 0.5\| falls as σ rises | pass |
| 3. Monte Carlo | 400k exact-sampling paths per τ ∈ {900, 300, 61, 60, 59, 30, 5, 1, 300.37, 59.61, 5.42, 1.73} × distance ∈ {−3, −1, −0.3, 0, 0.3, 1, 3} sd; \|emp − p\| < 3 SE | pass (84 cells) |
| 4. round trip | 20k random states, normal and t(4.5): implied_sigma(fair_yes(σ)) = σ to rtol 1e-9 where identified | pass |
| 5. m = 0 | depends only on Σ_obs/60 − K and σ_settle; step at K with ties → YES when σ_settle = 0 | pass |
| extra | closed-form variance sum = brute-force Σ min(u_j,u_k); dp/dσ = finite difference; reason codes; broadcasting | pass |

## Speed

One vectorized call over 1,000,000 rows with mixed τ: `fair_yes` 0.18 s, `implied_sigma` 0.23 s.

## Implied-σ reason codes

`ok`, `p_range` (p ∉ [0.03, 0.97]), `spread` (> $0.04), `near_half` (\|Φ⁻¹(p)\| < 0.25), `sign_mismatch` (market prices a move BRTI hasn't made; counted separately in Phase 4), `no_variance` (no ticks left), `settle_noise` (σ_settle alone exceeds what p implies).
