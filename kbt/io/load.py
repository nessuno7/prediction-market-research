"""Read converted parquet days (see kbt.io.convert).

    from kbt.io.load import load_day, load_range, days
    bt = load_day("2026-10-21", "brti_5hz")
    mk = load_range(None, None, "markets")       # every converted day
"""
from pathlib import Path
from typing import Iterator, List, Optional, Sequence, Tuple

import pandas as pd

from kbt.config import load_config

NAMES = ["brti_5hz", "brti_1hz", "book_deltas", "ticker", "trades", "markets", "control",
         "book_top", "book_checks", "clock_offset"]


def day_dir(day, cfg=None) -> Path:
    cfg = cfg or load_config()
    return cfg.paths.parquet_dir / day


def days(cfg=None) -> List[str]:
    """Converted days (folders with a manifest), sorted."""
    cfg = cfg or load_config()
    root = cfg.paths.parquet_dir
    if not root.exists():
        return []
    return sorted(p.name for p in root.iterdir() if (p / "_manifest.json").exists())


def load_day(day, name, columns: Optional[Sequence[str]] = None, cfg=None) -> pd.DataFrame:
    path = day_dir(day, cfg) / f"{name}.parquet"
    if not path.exists():
        raise FileNotFoundError(path)
    return pd.read_parquet(path, columns=list(columns) if columns else None)


def load_range(start: Optional[str], end: Optional[str], name, columns=None, cfg=None) -> pd.DataFrame:
    """Concatenate `name` over converted days in [start, end] (inclusive; None = open)."""
    frames = [df for _, df in iter_days(name, start, end, columns, cfg) if len(df)]
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    if name == "markets":
        df = df.drop_duplicates("ticker", keep="last").sort_values("close_ms").reset_index(drop=True)
    return df


def iter_days(name, start=None, end=None, columns=None, cfg=None) -> Iterator[Tuple[str, pd.DataFrame]]:
    for d in days(cfg):
        if (start and d < start) or (end and d > end):
            continue
        if (day_dir(d, cfg) / f"{name}.parquet").exists():
            yield d, load_day(d, name, columns, cfg)
