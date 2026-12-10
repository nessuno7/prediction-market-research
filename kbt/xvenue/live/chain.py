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


# ---------- claiming Limitless winnings (the only place here that sends a transaction) ----------

REDEEM_SELECTOR = "0x01b7037c"        # redeemPositions(address,bytes32,bytes32,uint256[])
CHAIN_ID_BASE = 8453


def ctf_balance(owner, token_id, rpc=BASE_RPC):
    """Outcome shares of `token_id` held by `owner`, in shares."""
    return _call(CTF_BASE, "0x00fdd58e" + _word(owner) + format(int(token_id), "064x"), rpc) / 10 ** USDC_DECIMALS


def resolved_on_chain(condition_id, rpc=BASE_RPC):
    """Whether the condition's payouts are reported (payoutDenominator > 0), i.e. it can be redeemed."""
    return _call(CTF_BASE, "0xdd34de67" + condition_id.lower().removeprefix("0x").rjust(64, "0"), rpc) > 0


def redeem_data(condition_id, collateral=USDC_BASE):
    """Calldata for redeemPositions(USDC, 0x0, conditionId, [1, 2]): pays out whichever side won. The same
    call the Limitless website sends when you claim."""
    w = lambda x: x.lower().removeprefix("0x").rjust(64, "0")
    return (REDEEM_SELECTOR + w(collateral) + "0" * 64 + w(condition_id) + w(hex(0x80))
            + w("2") + w("1") + w("2"))


def send_tx(private_key, to, data, rpc=BASE_RPC, wait_s=90):
    """Sign and send a contract call from the key's address on Base; returns (tx hash, ok or None if not
    mined within wait_s). Gas is estimated first, so a call that would revert raises here and costs nothing."""
    import time
    from eth_account import Account
    acct = Account.from_key(private_key)
    frm = acct.address
    gas = _rpc("eth_estimateGas", [{"from": frm, "to": to, "data": data}], rpc)
    price = _rpc("eth_gasPrice", [], rpc)
    tx = {"chainId": CHAIN_ID_BASE, "nonce": _rpc("eth_getTransactionCount", [frm, "pending"], rpc), "to": to,
          "data": data, "value": 0, "gas": int(gas * 1.3), "maxPriorityFeePerGas": max(price // 10, 1),
          "maxFeePerGas": price * 2, "type": 2}
    signed = acct.sign_transaction(tx)
    raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
    js = requests.post(rpc, json={"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction",
                                  "params": ["0x" + raw.hex().removeprefix("0x")]}, timeout=15).json()
    if "error" in js:
        raise RuntimeError(f"send refused: {js['error']}")
    h = js["result"]
    end = time.time() + wait_s
    while time.time() < end:
        time.sleep(2)
        rc = requests.post(rpc, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt",
                                      "params": [h]}, timeout=15).json().get("result")
        if rc:
            return h, int(rc.get("status", "0x0"), 16) == 1
    return h, None
