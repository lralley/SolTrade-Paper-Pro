# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to generate these regression tests.
"""Regression tests for extracting v1.1 from the Tkinter application."""
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from soltrade.common import Settings
from soltrade.engine import PaperEngine
from soltrade.storage import Database


class EmptyMarket:
    def discover(self, launch_feed, open_mints):
        return {}, 100.0, []

    def token_pairs(self, addresses):
        return []


class CoreExtractionTests(unittest.TestCase):
    def test_headless_import_without_network_or_third_party_packages(self):
        # A fresh interpreter prevents cached modules masking import dependencies.
        code = """
import sys
def guard(event, args):
    if event.startswith('socket.'):
        raise AssertionError(event)
sys.addaudithook(guard)
from soltrade.engine import PaperEngine
assert 'tkinter' not in sys.modules
assert 'soltrade.live' not in sys.modules
"""
        subprocess.run([sys.executable, "-S", "-c", code], check=True,
                       cwd=Path(__file__).resolve().parents[1])

    def test_empty_scan_persists_portfolio_and_reference_price(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "paper.db"
            db = Database(path)
            try:
                settings = Settings(auto_entries=False)
                result = PaperEngine(db, EmptyMarket()).run_cycle(settings, "", [])
                self.assertEqual(result["errors"], [])
                self.assertEqual(result["rows"], [])
                self.assertEqual(result["equity_sol"], result["state"]["cash_sol"])
            finally:
                db.close()
            reopened = Database(path)
            try:
                self.assertEqual(reopened.get_meta("last_sol_usd_reference"), 100.0)
                self.assertEqual(reopened.load_state(settings.start_bank_sol), result["state"])
            finally:
                reopened.close()
