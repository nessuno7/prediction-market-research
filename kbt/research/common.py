"""Shared plumbing for the Phase 4 research scripts: buckets, plot style, section files.

Each research script writes reports/phase4/sections/<key>.md (+ PNGs in reports/phase4/) and
returns a dict of headline numbers; kbt.research.run assembles research.md and the gate.
"""
import json

import numpy as np
import pandas as pd

TAU_BUCKETS = [(0, 60), (60, 180), (180, 450), (450, 900)]
INK, MUTED, GRID = "#1f1f1e", "#6b6a66", "#e6e5e1"
BLUE, ORANGE, AQUA, RED = "#256abf", "#eb6834", "#1f9e89", "#c4314b"   # fixed categorical order


def tau_bucket(tau_s):
    """Label like '[60,180)' for each tau (the last bucket is closed: [450,900])."""
    tau = np.asarray(tau_s, dtype="float64")
    out = np.full(len(tau), None, dtype=object)
    for i, (lo, hi) in enumerate(TAU_BUCKETS):
        last = i == len(TAU_BUCKETS) - 1
        sel = (tau >= lo) & ((tau <= hi) if last else (tau < hi))
        out[sel] = f"[{lo},{hi}]" if last else f"[{lo},{hi})"
    return out


def bucket_labels():
    return [f"[{lo},{hi}]" if i == len(TAU_BUCKETS) - 1 else f"[{lo},{hi})" for i, (lo, hi) in enumerate(TAU_BUCKETS)]


def out_dir(cfg):
    d = cfg.paths.reports_dir / "phase4"
    (d / "sections").mkdir(parents=True, exist_ok=True)
    return d


def write_section(cfg, key, lines, summary):
    d = out_dir(cfg) / "sections"
    (d / f"{key}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (d / f"{key}.json").write_text(json.dumps(summary, indent=1, default=_json_default), encoding="utf-8")
    return summary


def read_summary(cfg, key):
    p = out_dir(cfg) / "sections" / f"{key}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _json_default(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(type(o))


def plt_setup():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.size": 10, "axes.edgecolor": MUTED, "axes.labelcolor": INK, "xtick.color": MUTED,
                         "ytick.color": MUTED, "axes.spines.top": False, "axes.spines.right": False,
                         "axes.titlecolor": INK, "axes.titlelocation": "left"})
    return plt


def md_table(df, fmt=None, index=True):
    """Markdown table; fmt maps column -> format spec (default .4f for floats)."""
    fmt = fmt or {}
    cols = ([df.index.name or ""] if index else []) + list(df.columns)
    L = ["| " + " | ".join(str(c) for c in cols) + " |", "|" + "---|" * len(cols)]
    for idx, r in df.iterrows():
        cells = [(" · ".join(map(str, idx)) if isinstance(idx, tuple) else str(idx))] if index else []
        for c in df.columns:
            v = r[c]
            if isinstance(v, (float, np.floating)):
                cells.append("" if pd.isna(v) else format(v, fmt.get(c, ".4f")))
            elif isinstance(v, (int, np.integer)):
                cells.append(f"{v:,}")
            else:
                cells.append(str(v))
        L.append("| " + " | ".join(cells) + " |")
    return L


def quoted(df, cfg):
    """Rows with a usable two-sided quote: finite bid/ask, 0 < mid < 1, spread <= model.implied.max_spread."""
    ok = np.isfinite(df.bid) & np.isfinite(df.ask) & (df.ask > df.bid) & (df.spread <= cfg.model.implied.max_spread + 1e-9)
    return df[ok.to_numpy()]
