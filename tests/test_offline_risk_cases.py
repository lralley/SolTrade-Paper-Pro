# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to generate these tests.
"""Exercise the real quote adapter with simulated HTTP responses and no sockets."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from soltrade.common import Settings, WSOL
from soltrade.engine import PaperEngine
from soltrade.live import DataProvider
from soltrade.provider import ApiError
from soltrade.replay import FIXTURE, ReplayMarket, open_replay
from soltrade.strategy import assess_pair


def response(payload):
    reply = Mock(status_code=200)
    reply.json.return_value = payload
    return reply


class OfflineRiskTests(unittest.TestCase):
    def setUp(self):
        network = patch("socket.socket", side_effect=AssertionError("Network blocked"))
        network.start()
        self.addCleanup(network.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = open_replay(Path(folder.name) / "replay.db")
        self.addCleanup(self.db.close)
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.market = ReplayMarket(fixture, fixture["frames"][0])
        self.settings = Settings()
        self.engine = PaperEngine(self.db, self.market, quotes_require_key=False)
        self.transport = Mock()
        self.adapter = DataProvider(client=self.transport)
        self.addCleanup(self.adapter.close)

    def cycle(self):
        return self.engine.run_cycle(self.settings, "", [])

    def test_liquidity_boundary(self):
        pair = self.market.token_pairs(["fixture-DEMO"])[0]
        for offset, expected in [(0, True), (-0.01, False)]:
            with self.subTest(offset=offset):
                pair["liquidity"]["usd"] = self.settings.min_liquidity_usd + offset
                row = assess_pair(pair, {"replay"}, self.settings)
                self.assertEqual(row["qualified"], expected)
                self.assertEqual("liquidity" in row["rejection"], not expected)

    def test_malformed_quote_shapes_and_amounts(self):
        for payload in [[], None, {}, {"outAmount": 0}, {"outAmount": -1},
                        {"outAmount": True}, {"outAmount": 2.9}, {"outAmount": "many"},
                        {"outAmount": 2**64}]:
            with self.subTest(payload=payload):
                self.transport.get.return_value = response(payload)
                with self.assertRaises(ApiError):
                    self.adapter.jupiter_quote(WSOL, "fixture-DEMO", 500000000, "")

    def test_integer_and_string_amounts_supported(self):
        for amount in (1234, "1234"):
            with self.subTest(amount=amount):
                self.transport.get.return_value = response({"outAmount": amount})
                quote = self.adapter.jupiter_quote(WSOL, "fixture-DEMO", 500000000, "")
                self.assertEqual(quote["out_amount_raw"], 1234)

    def test_entry_reverse_quote_timeout_preserves_cash_and_history(self):
        before = self.db.load_state(5)
        self.transport.get.side_effect = [response({"outAmount": "500000000"}),
                                          TimeoutError("simulated quote timeout")]
        with patch.object(self.market, "jupiter_quote", self.adapter.jupiter_quote):
            result = self.cycle()
        self.assertEqual(self.transport.get.call_count, 2)
        self.assertEqual(result["rows"][0]["entry_status"], "NO ENTRY: quote unavailable")
        self.assertEqual(self.db.load_state(5), before)
        self.assertEqual(self.db.list_trades(), [])
        self.assertTrue(any("timeout" in log["message"] for log in self.db.list_logs()))

    def test_bad_exit_keeps_trade_open_then_valid_quote_can_close_it(self):
        self.cycle()
        before = self.db.load_state(5)
        self.transport.get.return_value = response({"outAmount": False})
        with patch.object(self.market, "jupiter_quote", self.adapter.jupiter_quote):
            self.cycle()
        after = self.db.load_state(5)
        self.assertEqual(after["cash_sol"], before["cash_sol"])
        self.assertEqual(after["realized_pnl_sol"], before["realized_pnl_sol"])
        position = after["positions"]["fixture-DEMO"]
        self.assertEqual(position["token_qty_raw"], before["positions"]["fixture-DEMO"]["token_qty_raw"])
        self.assertIn("invalid output amount", position["last_quote_error"])
        self.assertTrue(any("Exit quote unavailable" in log["message"] for log in self.db.list_logs()))
        self.assertEqual([t["status"] for t in self.db.list_trades()], ["OPEN"])
        self.market.price = 1300000
        self.cycle()
        trades = self.db.list_trades()
        self.assertEqual([(t["status"], t["exit_reason"]) for t in trades], [("CLOSED", "take_profit")])
