"""Network-free tests: python3 -m unittest -q test_offline"""
import unittest
from unittest import mock

import chains
import demix
import find_wallets as fw

USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"


def row(**k):
    return {"hash": "0xAA", "timeStamp": "100", "from": "0xF1", "to": "0xF2", "value": "5000000", "isError": "0",
            "contractAddress": USDT, "tokenDecimal": "6", **k}


def move(a, b, ts, amount=10.0, asset="USDT", tx=None):
    return {"chain": "tron", "hash": tx or f"{a}{b}{ts}", "ts": ts, "from": a, "to": b, "asset": asset, "amount": amount}


class Transfers(unittest.TestCase):
    def test_future_end_is_not_sent_to_etherscan(self):
        asked = []
        with mock.patch.object(chains, "block_at", lambda c, ts: asked.append(ts) or 1), \
                mock.patch.object(chains, "etherscan", return_value=[]):
            chains.evm_transfers("ethereum", "0xf1", 100, int(chains.time.time()) + 999, 10, True, "token")
        self.assertEqual(asked, [100])

    def test_known_token(self):
        t = chains.evm_transfer("ethereum", row(), "tokentx")
        self.assertEqual((t["asset"], t["amount"], t["from"]), ("USDT", 5.0, "0xf1"))

    def test_rejects_fake_token_zero_and_failed(self):
        self.assertIsNone(chains.evm_transfer("ethereum", row(contractAddress="0xbad"), "tokentx"))
        self.assertIsNone(chains.evm_transfer("ethereum", row(value="0"), "tokentx"))
        self.assertIsNone(chains.evm_transfer("ethereum", row(isError="1"), "txlist"))

    def test_tron_approval_is_not_transfer(self):
        self.assertIsNone(chains.tron_token({"type": "Approval", "value": "5"}))


class Finder(unittest.TestCase):
    def test_one_time_address(self):
        self.assertTrue(fw.forwards_all("D", [move("C", "D", 0), move("D", "W", 500)], "W"))
        self.assertFalse(fw.forwards_all("D", [move("C", "D", 0), move("D", "W", 500, 2.0)], "W"))
        self.assertFalse(fw.forwards_all("D", [move("D", "W", 0), move("C", "D", 500)], "W"))
        self.assertFalse(fw.forwards_all("D", [move("C", "D", 0), move("D", "X", 500)], "W"))

    def verdict(self, shared=0, usd=0.0, first=0, collect=1.0):
        look = {"collect": collect, "sampled": 8, "pay": 0.9, "paid": 50, "first": first}
        return fw.verdict({"shared": set(range(shared)), "usd": usd}, look, [100 * 86400])[0]

    def test_big_transfer_alone_is_not_enough(self):
        self.assertEqual(self.verdict(usd=1e6), "no")

    def test_replacement_and_shared(self):
        self.assertEqual(self.verdict(usd=1e6, first=100 * 86400), "LIKELY")
        self.assertEqual(self.verdict(shared=2), "LIKELY")
        self.assertEqual(self.verdict(usd=1e6, first=100 * 86400, collect=0.1), "no")


class Match(unittest.TestCase):
    def test_wallets_by_date(self):
        old = demix.hot_wallets("tron", demix.day("2025-11-07"))
        new = demix.hot_wallets("tron", demix.day("2026-12-01"))
        self.assertEqual(old, {"TWS1onJnNTg8tJHomceqxBxTsUB1DHh7PV"})
        self.assertEqual(new, {"TSBHPFbPUUntP8d3mZ4KzdCNJnFJDsDGCq"})

    def test_amounts(self):
        self.assertTrue(demix.amounts_match(4.14, 4.01, "TRX"))
        self.assertFalse(demix.amounts_match(3.0, 4.01, "TRX"))
        self.assertFalse(demix.amounts_match(200, 150, "USDT"))

    def test_same_payout_not_counted_twice(self):
        c = {"hash": "p1", "client": "A", "lag": 5, "deposit_chain": "tron"}
        self.assertEqual(demix.group_common([{"hash": "d1", "candidates": [c]}, {"hash": "d2", "candidates": [c]}], "B"), [])
        pair = [{"hash": "d1", "candidates": [c]}, {"hash": "d2", "candidates": [{**c, "hash": "p2"}]}]
        self.assertEqual(demix.group_common(pair, "B")[0][0], "A")

    def test_dust_sender_is_not_the_client(self):
        rows = [move("SPAM", "DEP", 120, 0.000003), move("CLIENT", "DEP", 100, 35.7)]
        with mock.patch.object(demix, "transfers", return_value=rows):
            self.assertEqual(demix.deposit_before(move("DEP", "HOT", 500, 35.6))["from"], "CLIENT")

    def test_one_swap_is_enough_for_own_address(self):
        c = {"client": "A", "hash": "p1", "lag": 24, "deposit_chain": "tron"}
        self.assertEqual(demix.group_common([{"hash": "d1", "candidates": [c]}], "B"), [])
        self.assertEqual(demix.group_common([{"hash": "d1", "candidates": [c]}], "A")[0][0], "A")

    def test_service_without_chainalysis(self):
        with mock.patch.object(demix, "trongrid", return_value={}), mock.patch.object(demix, "get_label", return_value=None), \
                mock.patch.object(demix, "transfers", return_value=[None] * demix.BUSY):
            self.assertTrue(demix.describe("tron", "A")["service"])


if __name__ == "__main__":
    unittest.main()
