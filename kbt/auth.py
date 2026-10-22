"""Kalshi credentials and request signing, re-exported from the recorder.

record_live.py stays the single source of truth so the recorder keeps working
unchanged. Credentials are only ever loaded through load_credentials().
"""
from record_live import auth_headers, load_credentials  # noqa: F401

__all__ = ["auth_headers", "load_credentials"]
