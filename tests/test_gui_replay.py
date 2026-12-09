# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to generate these GUI replay tests.
"""Check the shared ledger across the GUI and command-line entry points."""
import subprocess
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from meme_paper_pro import MemePaperProApp
from soltrade.replay import open_replay

ROOT = Path(__file__).resolve().parents[1]


class DashboardReplayTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "demo.db"

    def cli(self, action):
        return subprocess.check_output(
            [sys.executable, "-S", "-m", "soltrade.cli", action, "--db", str(self.path)],
            cwd=ROOT, text=True,
        )

    def test_dashboard_step_then_cli_exit(self):
        # Exercise the actual button callback without needing a graphical display.
        app = object.__new__(MemePaperProApp)
        app.db = open_replay(self.path)
        app.connection_label = Mock()
        app._render_cycle = Mock()
        try:
            with patch("socket.socket", side_effect=AssertionError("network unavailable")):
                app._advance_replay()
            cycle = app._render_cycle.call_args.args[0]
            self.assertEqual(len(cycle["state"]["positions"]), 1)
            self.assertIn("liquidity", cycle["rows"][1]["rejection"])
        finally:
            app.db.close()
        self.assertIn("Open positions: 1", self.cli("portfolio"))
        self.assertIn("5.140187 SOL", self.cli("step"))
        self.assertIn("DEMO CLOSED take_profit", self.cli("history"))

    def test_tk_button_and_restart(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        root.withdraw()
        self.addCleanup(root.destroy)
        with patch("socket.socket", side_effect=AssertionError("network unavailable")):
            app = MemePaperProApp(root, self.path)
            self.addCleanup(app.db.close)
            app.step_button.invoke()
            self.assertEqual(app.stat_labels["cash"].cget("text"), "4.499950 SOL")
            self.assertEqual(len(app.positions_tree.get_children()), 1)
            self.assertIn("liquidity", app.scanner_tree.item("candidate-1", "values")[-1])
            app.step_button.invoke()
            self.assertEqual(app.stat_labels["cash"].cget("text"), "5.140187 SOL")
            self.assertEqual(len(app.positions_tree.get_children()), 0)
            self.assertEqual(len(app.trades_tree.get_children()), 1)
            app.step_button.invoke()
            self.assertTrue(app.step_button.instate(["disabled"]))
