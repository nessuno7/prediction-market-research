"""Paced, retrying JSON GETs. One client per venue, built from config.yaml `xvenue`."""
import functools
import time

import requests

from kbt.config import load_config
from kbt.io.hist_fetch import Pacer

_RETRY_STATUS = {429, 500, 502, 503, 504}
_clients = {}


class HTTPError(RuntimeError):
    def __init__(self, status, url, body):
        super().__init__(f"HTTP {status} for {url}: {body[:300]}")
        self.status = status


class Client:
    def __init__(self, rate, timeout_s=30, retries=5, headers=None):
        self.pacer = Pacer(rate)
        self.timeout = timeout_s
        self.retries = retries
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json", "User-Agent": "kbt-research/1.0"})
        if headers:
            self.s.headers.update(headers)

    def get(self, url, params=None):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        for attempt in range(self.retries):
            self.pacer.wait()
            try:
                r = self.s.get(url, params=params, timeout=self.timeout)
            except requests.RequestException:
                if attempt == self.retries - 1:
                    raise
                time.sleep(2 ** attempt)
                continue
            if r.status_code in _RETRY_STATUS and attempt < self.retries - 1:
                wait = r.headers.get("Retry-After")
                time.sleep(float(wait) if wait and wait.replace(".", "", 1).isdigit() else 2 ** attempt)
                continue
            if r.status_code >= 400:
                raise HTTPError(r.status_code, r.url, r.text)
            return r.json()
        raise HTTPError(r.status_code, r.url, r.text)


@functools.lru_cache(maxsize=1)
def cfg():
    return load_config()


def xcfg():
    return cfg().xvenue


def client(venue, headers=None):
    """Shared client for a venue (one pacer per venue, so limits hold across calls)."""
    key = (venue, tuple(sorted((headers or {}).items())))
    if key not in _clients:
        c = xcfg()
        _clients[key] = Client(c.rates[venue], c.timeout_s, c.retries, headers)
    return _clients[key]


def url(name):
    return xcfg().urls[name].rstrip("/")
