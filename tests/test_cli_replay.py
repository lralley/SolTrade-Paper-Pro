# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to generate these offline replay tests.
"""Exercise the public CLI in fresh, network-blocked Python processes."""
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
LAUNCH = """
import runpy, sys
def guard(event, args):
    if event.startswith("socket."):
        raise AssertionError("network unavailable: " + event)
sys.addaudithook(guard)
runpy.run_module("soltrade.cli", run_name="__main__")
"""


class ReplayTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "replay.db"

    def run_cli(self, command, check=True):
        return subprocess.run([sys.executable, "-S", "-c", LAUNCH, command, "--db", str(self.db)],
                              cwd=ROOT, capture_output=True, text=True, check=check)

    def test_replay_across_restarts(self):
        self.assertIn("No candidates", self.run_cli("scan").stdout)
        first = self.run_cli("step").stdout
        self.assertIn("PAPER BUY #1", first)
        self.assertIn("liquidity <", first)
        self.assertIn("DEMO  score 8/8", self.run_cli("scan").stdout)
        self.assertIn("Open positions: 1", self.run_cli("portfolio").stdout)
        self.assertIn("DEMO OPEN", self.run_cli("history").stdout)
        self.assertIn("Open positions: 0", self.run_cli("step").stdout)
        self.assertIn("Cash 5.140187 SOL", self.run_cli("portfolio").stdout)
        self.assertIn("Replay complete", self.run_cli("step").stdout)
        self.assertEqual(self.run_cli("history").stdout.strip(), "#1 DEMO CLOSED take_profit")

    def test_invalid_command_creates_no_database(self):
        self.assertNotEqual(self.run_cli("buy", check=False).returncode, 0)
        self.assertFalse(self.db.exists())

    def test_existing_non_replay_ledger_is_preserved(self):
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        conn.commit()
        conn.close()
        before = self.db.read_bytes()
        self.assertNotEqual(self.run_cli("step", check=False).returncode, 0)
        self.assertEqual(self.db.read_bytes(), before)
