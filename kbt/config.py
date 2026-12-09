"""Load config.yaml into frozen dataclasses.

    from kbt.config import load_config
    cfg = load_config()            # repo-root config.yaml
    cfg.model.sigma_settle         # 0.005
    cfg.paths.parquet_dir          # absolute Path

Unknown or missing keys raise ConfigError, so a typo in config.yaml fails loudly
instead of silently falling back to a default.
"""
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple, Union

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "config.yaml"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Paths:
    raw_dir: Path
    parquet_dir: Path
    hist_dir: Path
    paper_dir: Path
    reports_dir: Path


@dataclass(frozen=True)
class Market:
    series: str
    rest_base: str
    demo_rest_base: str
    window_s: int
    settle_end_offset_s: int
    tick_size: float
    fee_type: str


@dataclass(frozen=True)
class Data:
    csv_chunk_rows: int
    book_levels: int
    book_stale_ms: int
    usable_min_coverage: float


@dataclass(frozen=True)
class Hist:
    rest_rate: float
    cf_rate: float
    brti_start: Optional[str]
    candle_part_markets: int


@dataclass(frozen=True)
class Clock:
    offset_window_s: int
    brti_stale_ms: int


@dataclass(frozen=True)
class Implied:
    min_abs_z: float
    p_min: float
    p_max: float
    max_spread: float


@dataclass(frozen=True)
class Model:
    sigma_settle: float
    drift: float
    cdf: str
    nu: Optional[float]
    implied: Implied


@dataclass(frozen=True)
class Vol:
    ewma_half_lives_min: Tuple[float, ...]
    constant_lookback_h: float
    seasonality_days: int
    implied_window_s: float
    checkpoints_s: Tuple[int, ...]
    har_windows_min: Tuple[int, ...]
    warmup_days: int
    min_target_coverage: float
    default: Optional[str]


@dataclass(frozen=True)
class Research:
    holdout_start: str
    recorded_holdout_frac: float
    hist_taus_s: Tuple[int, ...]
    rec_step_ms: int
    bootstrap_n: int


@dataclass(frozen=True)
class Fees:
    taker_rate: float
    maker_rate: float
    multiplier_taker: float
    multiplier_maker: float
    rounding: float
    maker_pays: bool


@dataclass(frozen=True)
class Backtest:
    latency_ms: float
    latency_stress_ms: Tuple[float, ...]
    fill_haircut: float
    book_resample_ms: int


@dataclass(frozen=True)
class Strategy:
    tau_min_s: float
    tau_max_s: float
    max_spread: float
    theta0: float
    k_sigma: float
    base_size: int
    kelly_frac: float
    max_pos_per_market: int
    cooldown_ms: int
    max_orders_per_market: int


@dataclass(frozen=True)
class Risk:
    max_contracts_per_order: int
    max_position_per_market: int
    max_open_markets: int
    max_daily_loss: float
    max_orders_per_minute: int
    reconcile_s: float


@dataclass(frozen=True)
class XRecorder:
    tiers: Tuple[str, ...]
    refresh_s: float
    fast_refresh_s: float
    fast_max_duration_s: float
    fast_interval_s: float
    slow_interval_s: float
    pre_open_s: float
    batch: int
    levels: int
    flush_s: float


@dataclass(frozen=True)
class XStream:
    levels: int
    pre_open_s: float
    post_close_s: float
    discovery_s: float
    relist_s: float
    retry_missing_s: float
    flush_s: float
    limitless_series: Tuple[str, ...]
    risky_assets: Tuple[str, ...]
    paper_series: Tuple[str, ...]
    paper_delays_s: Tuple[float, ...]


@dataclass(frozen=True)
class XVenue:
    timeout_s: float
    retries: int
    rates: Dict[str, float]
    urls: Dict[str, str]
    limitless_taker_rate: float
    predictfun_default_fee_bps: float
    recorder: XRecorder
    stream: XStream


@dataclass(frozen=True)
class Config:
    paths: Paths
    market: Market
    data: Data
    hist: Hist
    clock: Clock
    model: Model
    vol: Vol
    research: Research
    fees: Fees
    backtest: Backtest
    strategy: Strategy
    risk: Risk
    xvenue: XVenue


def _build(cls, data, where):
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: expected a mapping, got {type(data).__name__}")
    names = {f.name for f in fields(cls)}
    unknown = set(data) - names
    missing = names - set(data)
    if unknown:
        raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
    if missing:
        raise ConfigError(f"{where}: missing keys {sorted(missing)}")
    kwargs = {}
    for f in fields(cls):
        v = data[f.name]
        if is_dataclass(f.type):
            v = _build(f.type, v, f"{where}.{f.name}")
        elif isinstance(v, list):
            v = tuple(v)
        kwargs[f.name] = v
    return cls(**kwargs)


def _validate(cfg):
    if cfg.model.cdf not in ("normal", "t"):
        raise ConfigError(f"model.cdf must be 'normal' or 't', got {cfg.model.cdf!r}")
    if cfg.model.cdf == "t" and not cfg.model.nu:
        raise ConfigError("model.nu is required when model.cdf == 't'")
    if not 0 <= cfg.strategy.kelly_frac <= 0.1:
        raise ConfigError("strategy.kelly_frac must be in [0, 0.1]")
    if not 0 < cfg.backtest.fill_haircut <= 1:
        raise ConfigError("backtest.fill_haircut must be in (0, 1]")
    if cfg.fees.rounding <= 0:
        raise ConfigError("fees.rounding must be > 0")


def load_config(path: Union[str, Path, None] = None, root: Union[str, Path, None] = None) -> Config:
    """Load and validate a config file. Relative paths resolve against `root` (default: repo root)."""
    path = Path(path) if path is not None else DEFAULT_PATH
    root = Path(root) if root is not None else ROOT
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if isinstance(data.get("paths"), dict):
        data["paths"] = {k: (root / v).resolve() for k, v in data["paths"].items()}
    cfg = _build(Config, data, "config")
    _validate(cfg)
    return cfg
