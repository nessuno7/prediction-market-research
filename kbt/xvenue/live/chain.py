"""Read-only Base chain lookups over public JSON-RPC (eth_call / eth_getBalance). Sends no transactions."""
import requests

BASE_RPC = "https://mainnet.base.org"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CTF_BASE = "0xC9c98965297Bc527861c898329Ee280632B76e18"
USDC_DECIMALS = 6


def _word(addr):
    return addr.lower().removeprefix("0x").rjust(64, "0")


def _rpc(method, params, rpc=BASE_RPC):
    r = requests.post(rpc, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=10)
    r.raise_for_status()
    js = r.json()
    if "error" in js:
        raise RuntimeError(f"{method}: {js['error']}")
    return int(js["result"], 16)


def _call(to, data, rpc=BASE_RPC):
    return _rpc("eth_call", [{"to": to, "data": data}, "latest"], rpc)


def usdc_balance(owner, rpc=BASE_RPC):
    """USDC held by `owner` on Base, in dollars."""
    return _call(USDC_BASE, "0x70a08231" + _word(owner), rpc) / 10 ** USDC_DECIMALS


def usdc_allowance(owner, spender, rpc=BASE_RPC):
    """USDC `owner` lets `spender` move, in dollars."""
    return _call(USDC_BASE, "0xdd62ed3e" + _word(owner) + _word(spender), rpc) / 10 ** USDC_DECIMALS


def ctf_approved(owner, operator, rpc=BASE_RPC):
    """Whether `operator` may move `owner`'s outcome shares (needed to sell on Limitless)."""
    return bool(_call(CTF_BASE, "0xe985e9c5" + _word(owner) + _word(operator), rpc))


def eth_balance(owner, rpc=BASE_RPC):
    """ETH on Base (pays gas for one-time approvals), in ETH."""
    return _rpc("eth_getBalance", [owner, "latest"], rpc) / 1e18
