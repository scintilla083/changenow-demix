---
name: changenow-demix
description: Link the two sides of a ChangeNOW swap on Ethereum, Polygon and TRON, or find new ChangeNOW wallets. Use when the user gives a transaction hash and asks where the money went or came from through ChangeNOW, asks to demix or trace a ChangeNOW swap, or asks for current ChangeNOW hot wallets.
---

# ChangeNOW demix

Run the commands from the repository root, the folder that contains `demix.py`.

## Before the first run

- Python 3.10+ is required. There is nothing to install.
- `ETHERSCAN_API_KEY` and `TRONGRID_API_KEY` must be in the environment, in `.env`, or in the file named by `CHANGENOW_DEMIX_ENV`.
- If a key is missing, the script says which one. Ask the user to add it to `.env` themselves. Never print keys or the contents of `.env`.
- `CHAINALYSIS_IAPI_TOKEN` is optional. Do not ask for it.

## Link a swap

```bash
python3 demix.py <hash> --json out/result.json
```

Create `out/` first; it is git-ignored. The hash can be a deposit, a payout, or ChangeNOW's internal collection. Network and direction are detected.

- Allow up to 3 minutes per run.
- Run one search at a time: parallel runs hit the Etherscan limit.
- If the user knows the destination network, add `--to tron` (or `ethereum`, `polygon`) to make it faster.
- If nothing is found, try once with `--before 60 --limit 15`. Do not keep widening the window: that only adds coincidences.

## Read the result

- `STRONG link`: the address fits two or more swaps, or is the client's own address. Report it as a likely link.
- `WEAK link`: the address looks like a service, so the overlap may be accidental. Say so.
- `No strong link`: the rows marked `?` fit only by time and amount. Never present one of them as the answer.
- Compare the number of candidates with `expected by chance`. If they are close, the match means little.

The JSON holds `target`, `chain`, `forward` (true if the hash was a deposit), `client`, `events` (the client's swaps, each with its `candidates`) and `links` (common addresses with their `matches`).

## Report to the user

1. Say first whether a strong link was found.
2. Give deposit and payout hashes, addresses, amounts and UTC times. Write hashes and addresses in full.
3. Call it a lead, not proof. Confirmation comes from ChangeNOW's own records.
4. Mention the limits that apply: swaps between networks on the 2026 wallets are not confirmed by a known case, Polygon is covered only until 2026-07-16, and Arbitrum is skipped.

## Errors

| Message | What to do |
|---|---|
| `not a swap through known ChangeNOW wallets` | The transaction may not be ChangeNOW, or the wallet is new: run `find_wallets.py` for that network |
| `the transaction moves no known coin` | Only ETH, POL, TRX, USDT, USDC and DAI are supported |
| `Etherscan: rate limit` | Stop any other search and run again |
| `no known ChangeNOW wallet, network skipped` | Expected for Arbitrum |

## Find new wallets

```bash
python3 find_wallets.py tron
```

`LIKELY` and `CHECK` are candidates, not facts. Show the evidence to the user and add a wallet only after they agree:

```bash
python3 find_wallets.py --add tron <address> --from YYYY-MM-DD --evidence "why"
```

When a wallet has been replaced, also set its `to` date in `wallets.json`.
