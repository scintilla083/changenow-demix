"""Chain access: one uniform transfer list for Ethereum, Polygon, Arbitrum and TRON.

Keys: ETHERSCAN_API_KEY and TRONGRID_API_KEY, from the environment or a .env file next to this script
(set CHANGENOW_DEMIX_ENV to use another file). CHAINALYSIS_IAPI_TOKEN is optional: it only adds a label hint.
"""
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

ENV_FILE = Path(os.environ.get("CHANGENOW_DEMIX_ENV") or Path(__file__).with_name(".env"))

# Tokens are checked by contract: a symbol is easy to fake.
EVM = {
    "ethereum": {"id": 1, "native": "ETH", "tokens": {
        "0xdac17f958d2ee523a2206206994597c13d831ec7": "USDT",
        "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": "USDC",
        "0x6b175474e89094c44da98b954eedeac495271d0f": "DAI"}},
    "polygon": {"id": 137, "native": "POL", "tokens": {
        "0xc2132d05d31c914a87c6611c10748aeb04b58e8f": "USDT",
        "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359": "USDC",
        "0x2791bca1f2de4661ed88a30c99a7a9449aa84174": "USDC",
        "0x8f3cf7ad23cd3cadbd9735aff958023239c6a063": "DAI"}},
    "arbitrum": {"id": 42161, "native": "ETH", "tokens": {
        "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9": "USDT",
        "0xaf88d065e77c8cc2239327c5edb3a432268e5831": "USDC",
        "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8": "USDC",
        "0xda10009cbd5d07dd0cecc66161fc93d7c9000da1": "DAI"}},
}
CHAINS = [*EVM, "tron"]
TRON_USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
STABLES = {"USDT", "USDC", "DAI"}
NATIVE_ACTIONS = ("txlist", "txlistinternal")  # newer wallets also receive ETH through internal transfers


class ApiError(RuntimeError):
    pass


# ---------- common ----------

def load_tokens():
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            key, sep, value = line.strip().removeprefix("export ").partition("=")
            if sep and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))
    for key in ("ETHERSCAN_API_KEY", "TRONGRID_API_KEY"):
        if not os.environ.get(key):
            raise ApiError(f"missing key {key}; see .env.example")


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def norm(address):
    """EVM addresses are compared in lower case; in TRON case matters."""
    return address.lower() if address.startswith(("0x", "0X")) else address


class Pace:
    """At most one request per interval seconds, shared by all threads."""
    def __init__(self, interval):
        self.interval, self.lock, self.free_at = interval, threading.Lock(), 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            self.free_at = max(now, self.free_at) + self.interval
            delay = self.free_at - self.interval - now
        if delay > 0:
            time.sleep(delay)


# Free Etherscan plan: 3 requests per second.
ETHERSCAN_PACE, TRON_PACE = Pace(0.36), Pace(0.08)


def http_json(url, headers=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": "curl/8", "Accept": "application/json",
               "Content-Type": "application/json", **(headers or {})}
    error = ""
    for attempt in range(4):
        try:
            request = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except (urllib.error.URLError, TimeoutError, ValueError, ConnectionError) as exc:
            error = f"{type(exc).__name__} {getattr(exc, 'code', '')}"
            time.sleep(1 + attempt)
    # URL without its query: that is where the key is.
    raise ApiError(f"{url.split('?')[0]}: {error}")


# ---------- EVM ----------

def etherscan(chain, **params):
    params = {"chainid": EVM[chain]["id"], "apikey": os.environ["ETHERSCAN_API_KEY"], **params}
    for attempt in range(6):
        ETHERSCAN_PACE.wait()
        reply = http_json("https://api.etherscan.io/v2/api?" + urllib.parse.urlencode(params))
        result = reply.get("result")
        if "rate limit" in str(result).lower():
            time.sleep(1 + attempt)
            continue
        if reply.get("status") == "0" and result != []:
            raise ApiError(f"Etherscan {chain} {params.get('action')}: {result or reply.get('message')}")
        return result
    raise ApiError("Etherscan: rate limit (is another Etherscan job running?)")


@lru_cache(maxsize=None)
def block_at(chain, ts):
    return int(etherscan(chain, module="block", action="getblocknobytime", timestamp=ts, closest="before"))


def evm_transfer(chain, row, action):
    """Etherscan row -> transfer, or None (failed, zero, unknown token)."""
    if row.get("isError") == "1" or not int(row["value"]):
        return None
    if action == "tokentx":
        asset, decimals = EVM[chain]["tokens"].get(row["contractAddress"].lower()), int(row["tokenDecimal"] or 0)
    else:
        asset, decimals = EVM[chain]["native"], 18
    if not asset:
        return None
    return {"chain": chain, "hash": row["hash"].lower(), "ts": int(row["timeStamp"]), "from": row["from"].lower(),
            "to": row["to"].lower(), "asset": asset, "amount": int(row["value"]) / 10 ** decimals}


def evm_transfers(chain, address, start, end, limit, newest, kind):
    blocks = {"startblock": block_at(chain, start) if start else 0,
              # Etherscan rejects a future time, so read up to the latest block instead.
              "endblock": block_at(chain, end) if end and end < time.time() - 60 else 99999999999}
    found = []
    for action in {"native": NATIVE_ACTIONS, "token": ("tokentx",)}.get(kind, (*NATIVE_ACTIONS, "tokentx")):
        rows = etherscan(chain, module="account", action=action, address=address, page=1, offset=limit,
                         sort="desc" if newest else "asc", **blocks)
        found += [t for t in (evm_transfer(chain, row, action) for row in rows) if t]
    return found


# ---------- TRON ----------

def trongrid(path, body=None):
    TRON_PACE.wait()
    url = path if path.startswith("http") else "https://api.trongrid.io" + path
    return http_json(url, {"TRON-PRO-API-KEY": os.environ["TRONGRID_API_KEY"]}, body)


def tron_address(hex_address):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    raw = bytes.fromhex(hex_address)
    raw += hashlib.sha256(hashlib.sha256(raw).digest()).digest()[:4]
    number, out = int.from_bytes(raw, "big"), ""
    while number:
        number, rest = divmod(number, 58)
        out = alphabet[rest] + out
    return out


def tron_native(tx):
    """Plain TRX transfer or None."""
    if "raw_data" not in tx or tx.get("ret", [{}])[0].get("contractRet") != "SUCCESS":
        return None
    contract = tx["raw_data"]["contract"][0]
    if contract["type"] != "TransferContract":
        return None
    value = contract["parameter"]["value"]
    return {"chain": "tron", "hash": tx["txID"], "ts": tx.get("block_timestamp", 0) // 1000, "asset": "TRX",
            "from": tron_address(value["owner_address"]), "to": tron_address(value["to_address"]),
            "amount": value["amount"] / 1e6}


def tron_token(row):
    # This list also contains Approval rows.
    if row["type"] != "Transfer" or not int(row["value"]):
        return None
    return {"chain": "tron", "hash": row["transaction_id"], "ts": row["block_timestamp"] // 1000, "asset": "USDT",
            "from": row["from"], "to": row["to"], "amount": int(row["value"]) / 1e6}


def tron_transfers(address, start, end, limit, newest, side):
    query = f"limit={min(limit, 200)}&order_by=block_timestamp,{'desc' if newest else 'asc'}"
    query += f"&min_timestamp={start * 1000}" if start else ""
    query += f"&max_timestamp={end * 1000}" if end else ""
    query += {"in": "&only_to=true", "out": "&only_from=true"}.get(side, "")
    base, found = f"/v1/accounts/{address}/transactions", []
    for path, parse in ((f"{base}?{query}", tron_native),
                        (f"{base}/trc20?{query}&contract_address={TRON_USDT}", tron_token)):
        seen = 0
        while path and seen < limit:
            page = trongrid(path)
            seen += len(page.get("data", []))
            found += [t for t in map(parse, page.get("data", [])) if t]
            path = page.get("meta", {}).get("links", {}).get("next")
    return found


# ---------- entry points ----------

def transfers(chain, address, start=None, end=None, limit=200, newest=True, side=None, kind=None):
    """Transfers of an address in known coins; limit applies to each kind of transfer.

    side: "in", "out" or None; kind: "native", "token" or None (TRON always returns both)."""
    address = norm(address)
    rows = (tron_transfers(address, start, end, limit, newest, side) if chain == "tron"
            else evm_transfers(chain, address, start, end, limit, newest, kind))
    keep = {"in": lambda t: t["to"] == address, "out": lambda t: t["from"] == address}.get(side, lambda t: True)
    return sorted((t for t in rows if keep(t) and t["from"] != t["to"]), key=lambda t: t["ts"], reverse=newest)


def price(symbol, ts):
    """Dollar price of a coin at minute ts."""
    if symbol in STABLES:
        return 1.0
    rows = http_json("https://api.binance.com/api/v3/klines?symbol=%sUSDT&interval=1m&startTime=%d&limit=1"
                     % (symbol, (ts - 60) * 1000))
    if not rows:
        raise ApiError(f"no price for {symbol}")
    return float(rows[0][4])


def get_label(address):
    """Optional Chainalysis hint. Without a token or on an error it is just None."""
    token = os.environ.get("CHAINALYSIS_IAPI_TOKEN")
    if not token:
        return None
    try:
        items = http_json(f"https://iapi.chainalysis.com/clusters/{address}", {"Token": token}).get("items") or []
        return next((i["name"] for i in items if i.get("name")), None)
    except (ApiError, AttributeError) as exc:
        print(f"! no label: {exc}", file=sys.stderr)
        return None
