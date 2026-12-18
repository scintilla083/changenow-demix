#!/usr/bin/env python3
"""ChangeNOW demix: links the deposit and the payout of a swap across Ethereum, Polygon and TRON.

    python3 demix.py <hash of a deposit or a payout>

The network and the direction are detected: a ChangeNOW wallet (wallets.json) either received the money or sent it.
ChangeNOW replaces its wallets; find_wallets.py looks for new ones. Keys are described in chains.py.
"""
import argparse
import json
import sys
import time
from bisect import bisect_left, bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from chains import (CHAINS, EVM, STABLES, ApiError, etherscan, get_label, load_tokens, norm, price, transfers,
                    trongrid, tron_address, utc)
from find_wallets import day, read_registry

# What the client paid relative to what they got: min ratio, max ratio, plus a fixed fee in $.
# Measured on ETH -> TRX, ETH -> USDT TRC-20 and TRX <-> USDT within TRON; an assumption for other pairs.
LIMITS = {"stable": (0.98, 1.05, 6.0), "coin": (0.98, 1.20, 1.0)}
BUSY = 1000           # an ordinary client does not have this many transfers: probably a service
SWEEP_WAIT = 2 * 3600  # seconds within which ChangeNOW collects from a one-time address
# Usual pause from deposit to payout, s. Measured: TRON 21-33, Ethereum 109-136, Polygon 443 (one pair); Arbitrum is a guess.
USUAL_PAUSE = {"tron": 24, "ethereum": 120, "polygon": 440, "arbitrum": 120}
# Newer wallets (2026) collect the deposit 7-15 minutes later, after the payout; older ones did it right before.
LATE_SWEEP, EARLY_SWEEP = 430, -16
RESOLVE = 15          # collections per payout whose sender we look up
SHIFTS = (-5400, -2700, 2700, 5400)  # shifts in seconds for the coincidence check
PAGE = 10000


# ---------- wallets and the starting transaction ----------

def hot_wallets(chain, ts):
    """ChangeNOW wallets of a network at time ts; around a replacement both count as active."""
    return {norm(w["address"]) for w in read_registry() if w["chain"] == chain
            and (not w["from"] or ts >= day(w["from"]) - 86400) and (not w["to"] or ts <= day(w["to"]) + 2 * 86400)}


def any_hot(chain):
    return {norm(w["address"]) for w in read_registry() if w["chain"] == chain}


def locate(tx_hash):
    """(chain, time, addresses in the transaction). An EVM hash is looked up on every EVM network."""
    if not tx_hash.startswith("0x"):
        tx = trongrid("/wallet/gettransactionbyid", {"value": tx_hash})
        if not tx:
            raise ApiError("transaction not found on TRON")
        value = tx["raw_data"]["contract"][0]["parameter"]["value"]
        parties = [value["owner_address"], value.get("to_address")]
        if value.get("data", "").startswith("a9059cbb"):
            parties.append("41" + value["data"][32:72])
        info = trongrid("/wallet/gettransactioninfobyid", {"value": tx_hash})
        return "tron", info["blockTimeStamp"] // 1000, [tron_address(p) for p in parties if p]
    for chain in EVM:
        tx = etherscan(chain, module="proxy", action="eth_getTransactionByHash", txhash=tx_hash)
        if isinstance(tx, dict) and tx.get("from"):
            parties = [tx["from"], tx.get("to")]
            if tx["input"].startswith("0xa9059cbb"):
                parties.append("0x" + tx["input"][34:74])
            if not tx.get("blockNumber"):
                raise ApiError("transaction is not confirmed yet")
            block = etherscan(chain, module="proxy", action="eth_getBlockByNumber", tag=tx["blockNumber"], boolean="false")
            return chain, int(block["timestamp"], 16), [norm(p) for p in parties if p]
    raise ApiError("transaction not found on Ethereum, Polygon or Arbitrum")


def find_transfers(tx_hash, chain, ts, parties):
    """Money transfers inside the transaction; a batch withdrawal has many."""
    for address in dict.fromkeys(reversed(parties)):
        rows = [t for t in transfers(chain, address, start=ts - 3, end=ts + 3, limit=1000) if t["hash"] == tx_hash]
        if rows:
            return list({(t["from"], t["to"], t["asset"], t["amount"]): t for t in rows}.values())
    raise ApiError("the transaction moves no known coin (ETH, POL, TRX, USDT, USDC, DAI)")


# ---------- deposits and payouts ----------

def swept(deposit):
    """The deposit with its transfer to a ChangeNOW wallet, or None if the money went elsewhere."""
    chain, address = deposit["chain"], deposit["to"]
    if address in any_hot(chain):
        return None
    kind = "token" if deposit["asset"] in STABLES else "native"
    for t in transfers(chain, address, start=deposit["ts"], end=deposit["ts"] + SWEEP_WAIT,
                       limit=50, newest=False, kind=kind):
        if (t["from"] == address and t["asset"] == deposit["asset"] and t["ts"] >= deposit["ts"]
                and t["to"] in hot_wallets(chain, t["ts"])):
            return {**deposit, "sweep": t["hash"], "sweep_ts": t["ts"], "swept": t["amount"]}
    return None


def deposit_before(sweep):
    """The client's transfer to a one-time address before its collection.

    Spammers send dust to these addresses, so take the latest transfer worth at least half of the collection,
    or the largest one if the client paid in parts.
    """
    kind = "token" if sweep["asset"] in STABLES else "native"
    rows = transfers(sweep["chain"], sweep["from"], limit=200, kind=kind)
    found = [t for t in rows if t["to"] == sweep["from"] and t["asset"] == sweep["asset"]
             and 0 <= sweep["ts"] - t["ts"] <= SWEEP_WAIT]
    if not found:
        return None
    big = [t for t in found if t["amount"] >= sweep["amount"] / 2]
    paid = max(big, key=lambda t: t["ts"]) if big else max(found, key=lambda t: t["amount"])
    return {**paid, "sweep": sweep["hash"], "sweep_ts": sweep["ts"], "swept": sweep["amount"]}


def in_parallel(function, items):
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(function, items))


def client_deposits(client, chain, limit, around):
    """The client's deposits to ChangeNOW, closest in time to around."""
    rows = [t for t in transfers(chain, client, limit=1000, side="out")]
    rows = sorted(rows, key=lambda t: abs(t["ts"] - around))[:limit * 3]
    found = [d for d in in_parallel(swept, rows) if d]
    return sorted(found[:limit], key=lambda d: d["ts"])


def client_payouts(client, chain, limit, around):
    """ChangeNOW payouts to this client, closest in time to around."""
    rows = [t for t in transfers(chain, client, limit=1000, side="in") if t["from"] in hot_wallets(chain, t["ts"])]
    return sorted(sorted(rows, key=lambda t: abs(t["ts"] - around))[:limit], key=lambda t: t["ts"])


# ---------- matching ----------

def in_usd(t, amount=None):
    return (t["amount"] if amount is None else amount) * price(t["asset"], t["ts"])


def amounts_match(paid_in, paid_out, asset_out):
    low, high, fee = LIMITS["stable" if asset_out in STABLES else "coin"]
    return paid_out * low <= paid_in <= paid_out * high + fee


def wallet_rows(chain, side, moments, before, after):
    """Collections or payouts of all ChangeNOW wallets of a network, in a window around each moment."""
    found = {}
    for moment in moments:
        start, end = moment - before, moment + after
        for hot in hot_wallets(chain, moment):
            rows = transfers(chain, hot, start=start, end=end, limit=PAGE, side=side)
            for t in rows:
                # Transfers between their own wallets are not clients.
                if t["from"] not in any_hot(chain) or t["to"] not in any_hot(chain):
                    found[t["hash"], t["from"], t["to"], t["asset"]] = t
    return sorted(found.values(), key=lambda t: t["ts"])


def oddity(deposit_chain, pause):
    """How far the pause between deposit and payout is from the usual one."""
    return abs(pause - USUAL_PAUSE[deposit_chain])


def near(rows, times, moment, before, after):
    return rows[bisect_left(times, moment - before):bisect_right(times, moment + after)]


def candidates(events, forward, chains, before, after):
    """For every event: candidates for the other side, and how many matches chance alone gives.

    forward: the event is a deposit and we look for the payout; otherwise the reverse.
    """
    side, reach = ("out" if forward else "in"), max(map(abs, SHIFTS))
    # One request covers the window and the shifts used for the coincidence check.
    jobs = [(c, e) for c in chains for e in events]
    rows = in_parallel(lambda job: wallet_rows(job[0], side, [job[1]["ts"]], before + reach, after + reach), jobs)
    for (chain, event), found in zip(jobs, rows):
        event.setdefault("candidates", [])
        event.setdefault("random", 0.0)
        if not found:
            print(f"! {chain}: no ChangeNOW transfers around {utc(event['ts'])}", file=sys.stderr)
            continue
        moment, times, rates = event["ts"], [t["ts"] for t in found], {}

        def fits(t):
            if t["asset"] not in rates:
                rates[t["asset"]] = price(t["asset"], moment)
            value = t["amount"] * rates[t["asset"]]
            paid_in, paid_out = (event["usd"], value) if forward else (value, event["usd"])
            return amounts_match(paid_in, paid_out, (t if forward else event)["asset"])

        event["candidates"] += [{**t, "client": t["to"], "usd": t["amount"] * rates[t["asset"]], "lag": t["ts"] - moment}
                                for t in near(found, times, moment, before, after)
                                if fits(t)]
        # For a fresh swap the forward shifts are still in the future; counting them as empty would understate chance.
        past = [s for s in SHIFTS if moment + s + after < time.time()]
        event["random"] += sum(fits(t) for s in past for t in near(found, times, moment + s, before, after)) / len(past)


def group_common(events, client):
    """Addresses that fit two or more swaps through different transactions.

    The client's own address needs only one: a payout to the same address is very unlikely by chance.
    """
    matches = defaultdict(dict)
    for event in events:
        for c in sorted(event["candidates"], key=lambda c: oddity(c["deposit_chain"], c["lag"])):
            found = matches[c["client"]]
            if event["hash"] not in found and c["hash"] not in {m["hash"] for m in found.values()}:
                found[event["hash"]] = c
    return sorted(((a, m) for a, m in matches.items() if len(m) >= 2 or norm(a) == norm(client)), key=lambda item: -len(item[1]))


def describe(chain, address, own=False):
    """Does the address look like a service: a contract, a labelled entity or too many transfers.

    own: it is the client's own address; many transfers are then no argument against the link.
    """
    if chain == "tron":
        contract = trongrid("/wallet/getaccount", {"address": address, "visible": True}).get("type") == "Contract"
    else:
        code = etherscan(chain, module="proxy", action="eth_getCode", address=address, tag="latest")
        # EIP-7702: an ordinary wallet can carry delegate code too.
        contract = code not in ("0x", "") and not code.startswith("0xef0100")
    count = len(transfers(chain, address, limit=BUSY))
    label = get_label(address)
    return {"label": label, "contract": contract, "count": count, "service": bool(contract or label or (count >= BUSY and not own))}


# ---------- analysis ----------

def analyse(tx_hash, args):
    chain, ts, parties = locate(tx_hash)
    rows, hot = find_transfers(tx_hash, chain, ts, parties), hot_wallets(chain, ts)
    payout = next((t for t in rows if t["from"] in hot and t["to"] not in hot), None)
    forward = not payout
    if payout:
        start = payout
    else:
        # If given ChangeNOW's internal collection, step back to the client's deposit.
        rows = [deposit_before(t) if t["to"] in hot else t for t in rows]
        start = next((d for t in rows if t and (d := swept(t))), None)
        if not start:
            raise ApiError("not a swap through known ChangeNOW wallets; check wallets.json or run find_wallets.py")
    client = start["from"] if forward else start["to"]
    about = describe(chain, client)
    if about["contract"] or about["label"]:
        print(f"! {client} looks like a service: its other swaps may belong to other people, checking only this one", file=sys.stderr)
        events = [start]
    else:
        events = (client_deposits if forward else client_payouts)(client, chain, args.limit, start["ts"])
    if start["hash"] not in {e["hash"] for e in events}:
        events.append(start)
    for e in events:
        e["usd"] = in_usd(e, e["swept"] if forward else None)
    print(f"{chain}: client {'deposits' if forward else 'payouts'}: {len(events)}, searching: {', '.join(args.to)}",
          file=sys.stderr)
    for c in args.to:
        if not any_hot(c):
            print(f"! {c}: no known ChangeNOW wallet, network skipped (see find_wallets.py)", file=sys.stderr)
    known = [c for c in args.to if any_hot(c)]
    if not known:
        raise ApiError("no known ChangeNOW wallets on the selected networks")
    # The payout always follows the deposit, but the collection can come before or after the payout.
    before, after = (0, args.before * 60) if forward else (args.before * 60, args.after * 60)
    candidates(events, forward, known, before, after)
    if forward:
        for e in events:
            for c in e["candidates"]:
                c["deposit_chain"] = chain
    else:
        add_clients(events, client, args.before * 60)
    links = [{"address": a, "matches": m, **describe(next(iter(m.values()))["chain"], a, norm(a) == norm(client))}
             for a, m in group_common(events, client)[:5]]
    return {"target": start["hash"], "chain": chain, "forward": forward, "client": client, "events": events,
            "links": links}


def likely_first(event, client, before):
    """Collections to check: first from addresses the recipient paid to, then those with the usual delay."""
    paid = set()
    for chain in {c["chain"] for c in event["candidates"]}:
        if (chain == "tron") == (event["chain"] == "tron"):
            rows = transfers(chain, client, start=event["ts"] - before, end=event["ts"], limit=200, side="out")
            paid |= {(chain, t["to"], t["asset"]) for t in rows}

    def key(c):
        late = any(w["from"] and norm(w["address"]) == c["to"] for w in read_registry())
        return (c["chain"], c["from"], c["asset"]) not in paid, abs(c["lag"] - (LATE_SWEEP if late else EARLY_SWEEP))
    return sorted(event["candidates"], key=key)[:RESOLVE]


def add_clients(events, client, before):
    """Find out who funded the collections. One request each, so only the most likely are checked."""
    sweeps = {}
    for e in events:
        e["found"] = len(e["candidates"])
    for e, rows in zip(events, in_parallel(lambda e: likely_first(e, client, before), events)):
        e["candidates"] = rows
        sweeps.update({c["hash"] + c["from"]: c for c in rows})
    owners = dict(zip(sweeps, in_parallel(deposit_before, sweeps.values())))
    for e in events:
        e["candidates"] = [{**c, "client": d["from"], "deposit": d["hash"], "deposit_ts": d["ts"],
                            "deposit_chain": c["chain"], "lag": e["ts"] - d["ts"]}
                           for c in e["candidates"]
                           if (d := owners[c["hash"] + c["from"]]) and 0 <= e["ts"] - d["ts"] <= before]


# ---------- output ----------

def line(t):
    return f"{utc(t['ts'])} {t['amount']:.6f} {t['asset']} ({t['chain']})"


def report(result):
    events, target, forward = result["events"], result["target"], result["forward"]
    role, other = ("Sender", "recipient") if forward else ("Recipient", "sender")
    print(f"\n{role}: {result['client']} ({result['chain']}), swaps: {len(events)} (times in UTC)")
    linked = set()
    for link in result["links"]:
        same = norm(link["address"]) == norm(result["client"])
        expected = sum(e["random"] for e in events)
        if not link["service"]:
            linked |= set(link["matches"])
        print(f"\n{'WEAK link (looks like a service)' if link['service'] else 'STRONG link'}: {other} {link['address']}, "
              f"{len(link['matches'])} of {len(events)}{', SAME ADDRESS' if same else ''}")
        print(f"  transfers: {link['count']}{'+' if link['count'] >= BUSY else ''}, "
              f"contract: {'yes' if link['contract'] else 'no'}"
              + (f", Chainalysis hint: {link['label']}" if link["label"] else ""))
        print(f"  average chance candidates per swap: {expected / len(events):.1f}")
        for e in events:
            if c := link["matches"].get(e["hash"]):
                print(f"  {'*' if e['hash'] == target else ' '} {line(e)} <-> {line(c)}, ${e['usd']:.2f}, payout after {c['lag']} s")
                print(f"      {'deposit' if forward else 'payout '} {e['hash']}")
                print(f"      {'payout ' if forward else 'deposit'} {c.get('deposit', c['hash'])}")
    rest = [e for e in events if e["hash"] not in linked]
    if rest:
        print("\nNo strong link (only time and amount fit, which proves nothing):")
    for e in rest:
        same = [c for c in e["candidates"] if norm(c["client"]) == norm(result["client"])]
        print(f"  {'*' if e['hash'] == target else ' '} {line(e)}, ${e['usd']:.2f}, "
              f"{e.get('found', len(e['candidates']))} candidates, {e['random']:.1f} expected by chance\n      {e['hash']}")
        for c in (same or sorted(e["candidates"], key=lambda c: oddity(c["deposit_chain"], c["lag"])))[:3]:
            note = "SAME ADDRESS, " if c in same else ""
            print(f"      ? {note}{c['client']} {line(c)}, payout after {c['lag']} s, {c.get('deposit', c['hash'])}")
    print("\n* the swap you asked about: " + ("strong link found" if target in linked else "NO strong link"))
    print("Links are investigative leads inferred from time, amount and repetition, not proof of identity.")


def main():
    parser = argparse.ArgumentParser(description="Link the deposit and the payout of a ChangeNOW swap")
    parser.add_argument("tx", help="hash of a deposit or a payout")
    parser.add_argument("--to", nargs="+", choices=CHAINS, default=CHAINS, help="where to look for the other side")
    parser.add_argument("--before", type=int, default=30, help="how many minutes the deposit may precede the payout")
    parser.add_argument("--after", type=int, default=20, help="how many minutes the collection may lag behind the payout")
    parser.add_argument("--limit", type=int, default=8, help="how many of the client's swaps to check")
    parser.add_argument("--json", help="save the full result")
    args = parser.parse_args()
    try:
        load_tokens()
        tx_hash = args.tx.strip().lower()
        result = analyse(tx_hash, args)
    except ApiError as exc:
        sys.exit(f"Error: {exc}")
    report(result)
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
