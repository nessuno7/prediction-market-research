"""Paced, retrying JSON requests. One client per venue, built from config.yaml `xvenue`.

Clients are shared between threads (the recorder polls venues in parallel); the pacer is locked so a
venue's rate holds across threads.
"""
import functools
import threading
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
        self._lock = threading.Lock()
        self.timeout = timeout_s
        self.retries = retries
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json", "User-Agent": "kbt-research/1.0"})
        if headers:
            self.s.headers.update(headers)

    def _wait(self):
        with self._lock:
            self.pacer.wait()

    def get(self, url, params=None):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        return self._request("GET", url, params=params)

    def post(self, url, json_body):
        return self._request("POST", url, json=json_body)

    def _request(self, method, url, **kw):
        for attempt in range(self.retries):
            self._wait()
            try:
                r = self.s.request(method, url, timeout=self.timeout, **kw)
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
