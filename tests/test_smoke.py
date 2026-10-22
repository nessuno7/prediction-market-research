import dataclasses
from pathlib import Path

import pytest

import kbt
from kbt.config import ROOT, Config, ConfigError, load_config


def test_import():
    assert kbt.__version__


def test_load_default_config():
    cfg = load_config()
    assert isinstance(cfg, Config)
    assert cfg.market.series == "KXBTC15M"
    assert cfg.market.window_s == 60
    assert cfg.paths.parquet_dir == (ROOT / "data" / "parquet").resolve()
    assert isinstance(cfg.vol.checkpoints_s, tuple)


def test_config_is_frozen():
    cfg = load_config()
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.model.sigma_settle = 1.0


def _write_variant(tmp_path, old, new):
    text = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert old in text
    p = tmp_path / "config.yaml"
    p.write_text(text.replace(old, new, 1), encoding="utf-8")
    return p


def test_unknown_key_rejected(tmp_path):
    p = _write_variant(tmp_path, "  drift: 0.0", "  drift: 0.0\n  drfit: 1.0")
    with pytest.raises(ConfigError, match="unknown keys"):
        load_config(p)


def test_invalid_value_rejected(tmp_path):
    p = _write_variant(tmp_path, "cdf: normal", "cdf: cauchy")
    with pytest.raises(ConfigError, match="model.cdf"):
        load_config(p)


def test_paths_resolve_against_root(tmp_path):
    cfg = load_config(root=tmp_path)
    assert cfg.paths.raw_dir == (tmp_path / "data" / "live").resolve()


def test_auth_reexports_recorder():
    from kbt import auth
    import record_live

    assert auth.load_credentials is record_live.load_credentials
    assert auth.auth_headers is record_live.auth_headers
