# changenow-demix

[![tests](https://github.com/scintilla083/changenow-demix/actions/workflows/tests.yml/badge.svg)](https://github.com/scintilla083/changenow-demix/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Give it the hash of a ChangeNOW deposit or payout, and it looks for the other side of the swap on Ethereum, Polygon and TRON.

It is built for blockchain investigators. It uses public chain data, plain Python and no third-party packages.

> Results are investigative leads, not proof. Only ChangeNOW's own records can confirm a swap.

## Quick start

You need Python 3.10+ and two free API keys: [Etherscan](https://etherscan.io/apis) and [TronGrid](https://www.trongrid.io).

```bash
git clone https://github.com/scintilla083/changenow-demix
cd changenow-demix
cp .env.example .env      # put your keys here
python3 demix.py <hash of a deposit or a payout>
```

The script detects the network and the direction itself. A run takes from 20 seconds to 2 minutes.

Example output (all values are made up):

```text
Sender: <client address> (tron), swaps: 2 (times in UTC)

STRONG link: recipient <client address>, 2 of 2, SAME ADDRESS
  transfers: 120, contract: no
  average chance candidates per swap: 4.0
  * 2026-01-01 10:00:00 100.000000 USDT (tron) <-> 2026-01-01 10:00:25 350.000000 TRX (tron), $100.00, payout after 25 s
      deposit <hash>
      payout  <hash>
    ...
```

## How it works

```text
client ──> one-time deposit address ──> ChangeNOW wallet ──> recipient
```

1. Find the ChangeNOW wallets that were active on that date (`wallets.json`).
2. Collect the client's other ChangeNOW swaps too, not only the one you asked about.
3. For every swap, list the transfers on the other side that fit by time and by amount after the fee.
4. Look for an address that fits **several** swaps, or that is the client's own address.
5. Repeat the search with the time shifted, to show how many matches chance alone would give.

Since the wallets were replaced in 2026, ChangeNOW pays out before it collects the deposit: on TRON the payout comes 21–33 seconds after the deposit, and the collection 7–15 minutes after. Matching therefore counts from the deposit.

## Reading the result

| Output | Meaning |
|---|---|
| `STRONG link` | The address fits two or more swaps, or it is the client's own address |
| `WEAK link` | Same, but the address looks like a service: a contract, a labelled entity, or 1000+ transfers |
| `No strong link` | Only time and amount fit. Do not draw conclusions from it |
| `average chance candidates` | How many transfers would fit by accident. The higher it is, the less a single match means |

## What has been tested

| Route | Status |
|---|---|
| TRX ↔ USDT within TRON, current wallets | 8 swaps with a known answer: the right one ranked first in both directions |
| Ethereum → TRON, Ethereum → Polygon, Polygon → TRON, old wallets | Linked through repeated swaps or the same address |
| Between networks, current wallets | Runs, but not confirmed on a swap with a known answer |
| Polygon after 2026-07-16 | The new wallet is unknown |
| Arbitrum | No known wallet, so the network is skipped |

Supported coins: ETH, POL, TRX, USDT, USDC and DAI (USDT only on TRON). Fee limits were measured on ETH → TRX, ETH → USDT and TRX ↔ USDT; for other pairs they are an assumption. A swap into any other coin or network, such as Bitcoin, will not be found.

## Finding new wallets

ChangeNOW replaces its wallets from time to time. When results dry up, look for new ones:

```bash
python3 find_wallets.py tron ethereum
python3 find_wallets.py --add tron <address> --from 2026-08-18 --evidence "why"
```

The finder only suggests candidates, judging by how they collect and pay out and how they connect to known wallets. Nothing enters `wallets.json` without `--add`.

**Where the attributions come from:** two wallets are publicly labelled as ChangeNOW on Arkham ([TRON](https://arkm.com/explorer/address/TWS1onJnNTg8tJHomceqxBxTsUB1DHh7PV), [Ethereum](https://arkm.com/explorer/address/0xdd3d72c53ff982ff59853da71158bf1538b3ceee)). The others were derived from them on-chain. The reason for each is in `wallets.json`.

## Options

| `demix.py` option | Default | Meaning |
|---|---|---|
| `--to tron ethereum` | all | Networks to search for the other side |
| `--before 30` | 30 | Minutes the deposit may precede the payout |
| `--after 20` | 20 | Minutes the collection may lag behind the payout |
| `--limit 8` | 8 | How many of the client's swaps to check |
| `--json result.json` | off | Save the full result |

**Keys** are read from environment variables or from `.env` next to the scripts. To use another file, set `CHANGENOW_DEMIX_ENV=/path/to/file`.

**Chainalysis** is optional. With `CHAINALYSIS_IAPI_TOKEN` set, results also show entity labels, and a labelled address counts as a service. Without it everything else works the same.

**Rate limit:** run one search at a time. Free Etherscan keys allow 3 requests per second, and two searches in parallel will hit it.

## Use with an AI agent

The repository includes a skill: [`.claude/skills/changenow-demix`](.claude/skills/changenow-demix/SKILL.md). Open the repository in Claude Code and ask, for example, "find the other side of this ChangeNOW swap: `<hash>`". Other agents can read the same file as instructions.

## Tests

```bash
python3 -m unittest -v test_offline
```

The tests need neither keys nor network access.

## Disclaimer

This project is not affiliated with ChangeNOW, Etherscan, TronGrid or Chainalysis. Wallet attributions come from public labels and on-chain behaviour and may be wrong. Follow the law and respect privacy when you use the results.

## License

[MIT](LICENSE)
