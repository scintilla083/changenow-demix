#!/usr/bin/env python3
"""Finds new ChangeNOW wallets through their links to known ones (wallets.json).

    python3 find_wallets.py                    all networks
    python3 find_wallets.py tron ethereum      only these
    python3 find_wallets.py --add tron ADDRESS --from 2026-08-18 --evidence "why"

Signs:
  link         one-time addresses shared with a known wallet, or large transfers from it
  collection   money arrives from one-time addresses that forward everything they receive
  payouts      money leaves to many different recipients
  replacement  the wallet started close to the date the old one went quiet
These are candidates: an address enters the registry only through --add.
"""
import argparse
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from chains import CHAINS, EVM, STABLES, ApiError, get_label, load_tokens, norm, transfers, utc

REGISTRY = Path(__file__).with_name("wallets.json")
ROUGH_USD = {"ETH": 3000, "POL": 0.1, "TRX": 0.3}  # only for sorting by size
SAMPLE = 8           # one-time addresses to check per wallet
CANDIDATES = 6       # candidates to check in detail per network
ONE_TIME_MAX = 30    # a one-time address has few transfers
FORWARD_WAIT = 3600  # it forwards what it received within this many seconds
CHANGE_DAYS = 14     # allowed gap between the old wallet's end and the new one's start


def read_registry():
    return json.loads(REGISTRY.read_text())


def usd(transfer):
    return transfer["amount"] * ROUGH_USD.get(transfer["asset"], 1)


def day(text):
    return int(datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def in_parallel(function, items):
    """function for every item; one failing address does not stop the search."""
    def safe(item):
        try:
            return function(item)
        except ApiError as exc:
            print(f"! {item}: {exc}", file=sys.stderr)
            return None
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(safe, items))


@lru_cache(maxsize=None)
def short_history(chain, address, kind=None):
    """Latest transfers of an address; one request is enough to tell whether it is one-time."""
    return transfers(chain, address, limit=ONE_TIME_MAX + 1, kind=kind)


# ---------- signs ----------

def forwards_all(address, history, wallet):
    """Is the address one-time: it received money and soon sent nearly all of it to wallet."""
    if len(history) > ONE_TIME_MAX:
        return False
    for out in history:
        if out["from"] != address or out["to"] != wallet:
            continue
        for got in history:
            if (got["to"] == address and got["asset"] == out["asset"] and 0 <= out["ts"] - got["ts"] <= FORWARD_WAIT
                    and 0.8 * got["amount"] <= out["amount"] <= got["amount"] * 1.001):
                return True
    return False


def senders_of(rows, wallet):
    """{sender to wallet: kind of coin}, newest first."""
    found = {}
    for t in rows:
        if t["to"] == wallet:
            found.setdefault(t["from"], "token" if t["asset"] in STABLES else "native")
    return found


def deposit_addresses(chain, wallet, rows):
    """{one-time address: its transfers} among the latest senders to wallet, and the sample size."""
    senders = list(senders_of(rows, wallet).items())[:SAMPLE]
    histories = in_parallel(lambda s: short_history(chain, *s), senders)
    return {a: h for (a, _), h in zip(senders, histories) if h and forwards_all(a, h, wallet)}, len(senders)


def fingerprint(chain, wallet):
    """Does the address behave like an exchanger's wallet."""
    rows = transfers(chain, wallet, limit=200)
    if not rows:
        return None
    paid = [t["to"] for t in rows if t["from"] == wallet]
    # Cheap filter: an exchanger has many senders and many recipients.
    if len(senders_of(rows, wallet)) < 5 or len(set(paid)) < 5:
        return {"collect": 0, "sampled": 0, "pay": 0, "paid": len(paid), "first": None, "last": rows[0]["ts"]}
    oldest = transfers(chain, wallet, limit=1, newest=False)
    one_time, sampled = deposit_addresses(chain, wallet, rows)
    return {"collect": len(one_time) / sampled if sampled else 0, "sampled": sampled,
            "pay": len(set(paid)) / len(paid) if paid else 0, "paid": len(paid),
            "first": oldest[0]["ts"] if oldest else None, "last": rows[0]["ts"]}


# ---------- candidates ----------

def collect_links(seed, target):
    """Where a known wallet leads: {(chain, address): {"shared": addresses, "usd": amount}}."""
    chain, wallet = seed["chain"], norm(seed["address"])
    end = day(seed["to"]) if seed["to"] else None
    # Look at the end of the wallet's life: the move and its last clients are there.
    before = transfers(chain, wallet, end=end, limit=200) if end else []
    recent = transfers(chain, wallet, limit=200)
    links = defaultdict(lambda: {"shared": set(), "usd": 0.0})
    for t in {(t["hash"], t["to"], t["asset"]): t for t in before + recent}.values():
        if t["from"] == wallet:
            links[chain, t["to"]]["usd"] += usd(t)
    one_time = {**deposit_addresses(chain, wallet, recent)[0],
                **(deposit_addresses(chain, wallet, before)[0] if before else {})}
    # An EVM address exists on every EVM network, so its traces may be on another one (target).
    for a, history in zip(one_time, in_parallel(lambda a: short_history(target, a), one_time)):
        for t in history or []:
            if t["from"] == a and t["to"] != wallet and forwards_all(a, history, t["to"]):
                links[target, t["to"]]["shared"].add(a)
    print(f"  {chain} {wallet}: {len(one_time)} one-time addresses, {len(links)} links", file=sys.stderr)
    return links


def pick_candidates(links, chain):
    """Strongest links on a network: by shared addresses first, then by amount."""
    found = [(address, link) for (c, address), link in links.items() if c == chain]
    by_shared = [f for f in sorted(found, key=lambda f: -len(f[1]["shared"])) if f[1]["shared"]][:CANDIDATES // 2]
    by_usd = sorted(found, key=lambda f: -f[1]["usd"])
    return list(dict(by_shared + [f for f in by_usd if f not in by_shared][:CANDIDATES - len(by_shared)]).items())


def verdict(link, look, seeds_end):
    """Behaviour is required, plus a link that an ordinary transfer to an exchange would not explain."""
    behaves = look["collect"] >= 0.5 and look["sampled"] >= 5 and look["pay"] >= 0.5 and look["paid"] >= 10
    replaced = look["first"] is not None and any(abs(look["first"] - end) <= CHANGE_DAYS * 86400 for end in seeds_end)
    if behaves and (len(link["shared"]) >= 2 or (replaced and link["usd"] >= 10_000)):
        return "LIKELY", replaced
    if len(link["shared"]) >= 2 or (behaves and (replaced or link["shared"])):
        return "CHECK", replaced
    return "no", replaced


def seeds_for(chain, registry):
    """Known wallets of the network. If there are none, follow one-time addresses from other EVM networks."""
    own = [w for w in registry if w["chain"] == chain]
    return own or [w for w in registry if chain in EVM and w["chain"] in EVM]


def search(chain, registry):
    known = {(w["chain"], norm(w["address"])) for w in registry}
    links = defaultdict(lambda: {"shared": set(), "usd": 0.0})
    for found in in_parallel(lambda seed: collect_links(seed, chain), seeds_for(chain, registry)):
        for key, link in (found or {}).items():
            links[key]["shared"] |= link["shared"]
            links[key]["usd"] += link["usd"]
    jobs = [(a, link) for a, link in pick_candidates(links, chain) if (chain, a) not in known]
    looks = in_parallel(lambda job: fingerprint(chain, job[0]), jobs)
    result = []
    for (address, link), look in zip(jobs, looks):
        if look:
            ends = [day(w["to"]) for w in registry if w["to"] and w["chain"] == chain]
            word, replaced = verdict(link, look, ends)
            result.append({"chain": chain, "address": address, "verdict": word, "shared": sorted(link["shared"]),
                           "usd": link["usd"], "replaced": replaced, **look})
    order = {"LIKELY": 0, "CHECK": 1, "no": 2}
    return sorted(result, key=lambda r: (order[r["verdict"]], -len(r["shared"]), -r["usd"]))


# ---------- output and registry ----------

def report(result):
    for r in result:
        if r["verdict"] == "no":
            continue
        print(f"\n{r['verdict']}: {r['chain']} {r['address']}")
        print(f"  link: {len(r['shared'])} shared one-time addresses, about ${r['usd']:,.0f} received from known wallets")
        print(f"  collection: {r['collect']:.0%} of {r['sampled']} senders are one-time; "
              f"payouts: {r['pay']:.0%} distinct recipients of {r['paid']}")
        print(f"  active from {utc(r['first'])} to {utc(r['last'])}" + (", started near the replacement" if r["replaced"] else ""))
        label = get_label(r["address"])
        if label:
            print(f"  Chainalysis hint: {label}")
    print("\nRejected: " + (", ".join(f"{r['chain']} {r['address']}" for r in result if r["verdict"] == "no") or "none"))


def add_wallet(chain, address, start, evidence):
    registry, address = read_registry(), norm(address)
    if any(w["chain"] == chain and norm(w["address"]) == address for w in registry):
        raise ApiError("this wallet is already in the registry")
    if start:
        day(start)
    registry.append({"chain": chain, "address": address, "from": start, "to": None, "evidence": evidence})
    REGISTRY.write_text("[\n" + ",\n".join("  " + json.dumps(w, ensure_ascii=False) for w in registry) + "\n]\n")
    print(f"Added {chain} {address}")


def main():
    parser = argparse.ArgumentParser(description="Find ChangeNOW wallets")
    parser.add_argument("chains", nargs="*", help="networks: " + ", ".join(CHAINS))
    parser.add_argument("--add", nargs=2, metavar=("CHAIN", "ADDRESS"), help="add a verified wallet to the registry")
    parser.add_argument("--from", dest="start", help="active since, YYYY-MM-DD")
    parser.add_argument("--evidence", help="why this is ChangeNOW")
    parser.add_argument("--json", help="save the result")
    args = parser.parse_args()
    if wrong := [c for c in args.chains + (args.add or [])[:1] if c not in CHAINS]:
        parser.error(f"unknown network {wrong[0]}")
    if args.add and not args.evidence:
        parser.error("--add needs --evidence")
    try:
        if args.add:
            return add_wallet(*args.add, args.start, args.evidence)
        load_tokens()
        chains = args.chains or CHAINS
        registry = read_registry()
        result = []
        for chain in chains:
            result += search(chain, registry)
    except (ApiError, ValueError) as exc:
        sys.exit(f"Error: {exc}")
    report(result)
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
