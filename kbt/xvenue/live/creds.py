"""Trading credentials for Polymarket and Limitless, read from environment variables / .env.

Values are wrapped in Secret, whose repr and str never show them, so an accidental print, log line or
traceback shows "Secret(****)". Nothing here prints, logs or writes a credential. Error messages name the
missing or malformed variable, never its value.

.env variables:
    POLYMARKET_PRIVATE_KEY   key of the wallet that controls the Polymarket account (MetaMask export, 0x + 64 hex)
    POLYMARKET_WALLET        the account wallet address shown in the polymarket.com profile menu
    LIMITLESS_PRIVATE_KEY    key of the wallet that signs Limitless orders (EOA trading mode)
    LIMITLESS_TOKEN_ID       API token id from limitless.exchange > profile > Api keys > Derive
    LIMITLESS_TOKEN_SECRET   API token secret (shown once when derived)
"""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[3]

KEY_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

VARS = {
    "polymarket": ("POLYMARKET_PRIVATE_KEY", "POLYMARKET_WALLET"),
    "limitless": ("LIMITLESS_PRIVATE_KEY", "LIMITLESS_TOKEN_ID", "LIMITLESS_TOKEN_SECRET"),
}


class CredentialError(SystemExit):
    pass


@dataclass(frozen=True)
class Secret:
    value: str = field(repr=False)

    def __repr__(self):
        return "Secret(****)"

    __str__ = __repr__


@dataclass(frozen=True)
class TradeCredentials:
    pm_key: Secret = None
    pm_wallet: str = None
    lim_key: Secret = None
    lim_token_id: Secret = None
    lim_secret: Secret = None

    def has(self, venue):
        return (self.pm_key is not None) if venue == "polymarket" else (self.lim_key is not None)


def _key(name):
    v = os.getenv(name, "").strip()
    if not KEY_RE.match(v):
        raise CredentialError(f"{name} is not a 0x + 64 hex private key (check .env; the value is not shown)")
    return Secret(v if v.startswith("0x") else "0x" + v)


def _addr(name):
    v = os.getenv(name, "").strip()
    if not ADDR_RE.match(v):
        raise CredentialError(f"{name} is not a 0x + 40 hex address (check .env)")
    return v


def _text(name):
    v = os.getenv(name, "").strip()
    if not v:
        raise CredentialError(f"{name} is empty (check .env)")
    return Secret(v)


def load_trade_credentials(venues=("polymarket", "limitless"), env_file=None):
    """Load the credentials of `venues` from the environment (after loading .env without overriding
    variables already set). Exits with the names of missing variables, never their values."""
    load_dotenv(env_file or ROOT / ".env", override=False)
    missing = [n for v in venues for n in VARS[v] if not os.getenv(n, "").strip()]
    if missing:
        raise CredentialError("missing in .env: " + ", ".join(missing))
    kw = {}
    if "polymarket" in venues:
        kw.update(pm_key=_key("POLYMARKET_PRIVATE_KEY"), pm_wallet=_addr("POLYMARKET_WALLET"))
    if "limitless" in venues:
        kw.update(lim_key=_key("LIMITLESS_PRIVATE_KEY"), lim_token_id=_text("LIMITLESS_TOKEN_ID"),
                  lim_secret=_text("LIMITLESS_TOKEN_SECRET"))
    return TradeCredentials(**kw)
