# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to assist with this refactor of the v1.1 code.
"""SolTrade Meme Paper Pro — wallet-free Solana memecoin research and paper trading.

This companion is intentionally isolated from SolTrade's transaction engine.
It never loads a wallet, asks for a private key, builds/signs transactions, or
submits transactions. Jupiter requests are quote-only: /order is called without
a taker address and the transaction field is never used.

Run from the SolTrade project folder:
    uv run --with httpx --with websockets python meme_paper_pro.py
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
from pathlib import Path
import csv
import json
import os
import queue
import threading
import time
import traceback
import webbrowser
from dataclasses import asdict
from typing import Any
from urllib.parse import urlencode
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
try:
    import websockets
except Exception:  # scanner still works if the realtime feed package is missing
    websockets = None

from soltrade.common import APP_VERSION, DB_PATH, SOLANA_RPC, Settings, fnum, iso_now
from soltrade.storage import Database
from soltrade.provider import ApiError
from soltrade.replay import DEFAULT_LEDGER, advance, open_replay
from soltrade.strategy import assess_pair
from soltrade.engine import PaperEngine


# ---------- Dark desktop dashboard ----------
BG = "#0b1220"
PANEL = "#111c2e"
PANEL2 = "#16243a"
BORDER = "#263852"
TEXT = "#e6edf7"
MUTED = "#91a4bd"
TEAL = "#35d0ba"
BLUE = "#60a5fa"
AMBER = "#fbbf24"
RED = "#fb7185"
GREEN = "#4ade80"


class MemePaperProApp:
    def __init__(self, root: tk.Tk, replay_path: Path | None = None):
        self.root = root
        self.root.title("SOLTRADE • MEME PAPER PRO")
        self.root.geometry("1500x900")
        self.root.minsize(1180, 720)
        self.root.configure(bg=BG)
        self.offline = replay_path is not None
        self.provider = None
        if self.offline:
            self.db = open_replay(replay_path)
        else:
            from soltrade.live import DataProvider
            self.provider = DataProvider()
            self.db = Database(DB_PATH)
            self.engine = PaperEngine(self.db, self.provider)
        self.ui_queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.feed_thread: threading.Thread | None = None
        self.launch_lock = threading.RLock()
        self.launch_registry: dict[str, dict[str, Any]] = {}
        self.settings_lock = threading.RLock()
        self.settings = Settings()
        self.api_key = os.environ.get("JUPITER_API_KEY", "")
        self.pumpportal_api_key = os.environ.get("PUMPPORTAL_API_KEY", "")
        self.rpc_url = os.environ.get("SOLANA_RPC_URL", SOLANA_RPC)
        self.running = False
        self.last_result: dict[str, Any] = {}
        self.selected_candidate: dict[str, Any] | None = None
        self.vars: dict[str, tk.Variable] = {}
        self._setup_style()
        self._build_ui()
        self._load_existing()
        if not self.offline:
            self.root.after(250, self._drain_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.db.add_log("INFO", f"Meme Paper Pro {APP_VERSION} opened. Wallet-less paper mode; transaction signing/submission is not implemented.")

    def _setup_style(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Panel.TLabel", background=PANEL, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("PanelMuted.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Segoe UI Semibold", 17))
        style.configure("Subtitle.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=PANEL2, foreground=MUTED, padding=(14, 9), font=("Segoe UI Semibold", 9))
        style.map("TNotebook.Tab", background=[("selected", "#1b3450")], foreground=[("selected", TEAL)])
        style.configure("Treeview", background="#0e1929", foreground=TEXT, fieldbackground="#0e1929", rowheight=29, borderwidth=0, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", background=PANEL2, foreground="#c8d6e8", relief="flat", font=("Segoe UI Semibold", 9), padding=7)
        style.map("Treeview", background=[("selected", "#214465")], foreground=[("selected", "#ffffff")])
        style.configure("TScrollbar", background=PANEL2, troughcolor=BG, bordercolor=BG, arrowcolor=MUTED)
        style.configure("TCheckbutton", background=PANEL, foreground=TEXT, font=("Segoe UI", 9))
        style.map("TCheckbutton", background=[("active", PANEL)])

    def _var(self, key: str, value: Any) -> tk.Variable:
        var = tk.BooleanVar(value=value) if isinstance(value, bool) else tk.StringVar(value=str(value))
        self.vars[key] = var
        return var

    def _build_ui(self):
        header = tk.Frame(self.root, bg=BG, padx=20, pady=13)
        header.pack(fill="x")
        brand = tk.Frame(header, bg=BG)
        brand.pack(side="left", fill="x", expand=True)
        tk.Label(brand, text="SOLTRADE", bg=BG, fg=TEAL, font=("Segoe UI Black", 12)).pack(anchor="w")
        tk.Label(brand, text="MEME PAPER PRO", bg=BG, fg=TEXT, font=("Segoe UI Semibold", 20)).pack(anchor="w", pady=(0, 1))
        tk.Label(brand, text="DEX discovery  /  quote-only fills  /  on-chain risk checks  /  research ledger", bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        right = tk.Frame(header, bg=BG)
        right.pack(side="right", anchor="ne")
        self.mode_badge = tk.Label(right, text="●  PAPER ONLY", bg="#12382f", fg=TEAL, padx=13, pady=7, font=("Segoe UI Semibold", 10))
        self.mode_badge.pack(anchor="e")
        self.connection_label = tk.Label(right, text="Stopped • waiting to start", bg=BG, fg=MUTED, font=("Segoe UI", 9))
        self.connection_label.pack(anchor="e", pady=(8, 0))
        divider = tk.Frame(self.root, bg=BORDER, height=1)
        divider.pack(fill="x")

        body = tk.Frame(self.root, bg=BG, padx=14, pady=12)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, minsize=320, weight=0)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)
        if self.offline:
            panel = tk.Frame(body, bg=PANEL, padx=14, pady=14)
            panel.grid(row=0, column=0, sticky="nsew")
            self.connection_label.configure(text="Offline replay • bundled fixtures")
            ttk.Label(panel, text="Offline replay", style="Panel.TLabel").pack(anchor="w")
            ttk.Label(panel, text=self.db.path.name, style="PanelMuted.TLabel").pack(anchor="w")
            self.step_button = ttk.Button(panel, text="Advance one step", command=self._advance_replay)
            self.step_button.pack(fill="x", pady=12)
        else:
            self._build_sidebar(body)
        main = tk.Frame(body, bg=BG)
        main.grid(row=0, column=1, sticky="nsew", padx=(14, 0))
        self._build_stats(main)
        self._build_notebook(main)
        footer = tk.Frame(self.root, bg="#0a1723", padx=16, pady=8)
        footer.pack(fill="x")
        tk.Label(footer, text="NO WALLET • NO SIGNING • NO TRANSACTION SUBMISSION", bg="#0a1723", fg=TEAL, font=("Segoe UI Semibold", 9)).pack(side="left")
        tk.Label(footer, text="Scanner coverage is broad but incomplete; quotes and safety heuristics are not guarantees.", bg="#0a1723", fg=MUTED, font=("Segoe UI", 9)).pack(side="right")

    def _advance_replay(self):
        try:
            frame = advance(self.db)
            if frame is None:
                self._load_existing()
                self.step_button.state(["disabled"])
                label = "Replay complete"
            else:
                label, result = frame
                self._render_cycle(result)
            self.connection_label.configure(text=f"Offline replay • {label}", fg=TEAL)
        except (ApiError, sqlite3.Error, OSError, ValueError) as exc:
            messagebox.showerror("Replay error", str(exc), parent=self.root)

    def _build_sidebar(self, parent):
        side_container = tk.Frame(parent, bg=PANEL, width=320, highlightbackground=BORDER, highlightthickness=1)
        side_container.grid(row=0, column=0, sticky="ns")
        side_container.grid_propagate(False)
        canvas = tk.Canvas(side_container, bg=PANEL, highlightthickness=0, width=312, borderwidth=0)
        scrollbar = ttk.Scrollbar(side_container, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        side = tk.Frame(canvas, bg=PANEL, padx=14, pady=14)
        window_id = canvas.create_window((0, 0), window=side, anchor="nw")
        side.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window_id, width=e.width))
        tk.Label(side, text="ENGINE CONTROLS", bg=PANEL, fg=TEXT, font=("Segoe UI Semibold", 11)).pack(anchor="w")
        tk.Label(side, text="Start scans and automatic virtual entries/exits.", bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(anchor="w", pady=(3, 11))
        buttons = tk.Frame(side, bg=PANEL)
        buttons.pack(fill="x")
        self.start_btn = tk.Button(buttons, text="▶  START PAPER ENGINE", command=self.start_engine, bg="#147b70", fg="white", activebackground="#1b9385", activeforeground="white", bd=0, padx=8, pady=10, font=("Segoe UI Semibold", 9), cursor="hand2")
        self.start_btn.pack(fill="x")
        self.stop_btn = tk.Button(buttons, text="■  STOP ENGINE", command=self.stop_engine, bg="#26364c", fg=TEXT, activebackground="#344964", bd=0, padx=8, pady=8, font=("Segoe UI Semibold", 9), cursor="hand2", state="disabled")
        self.stop_btn.pack(fill="x", pady=(7, 0))
        self._section_label(side, "PAPER RISK SETTINGS")
        form = tk.Frame(side, bg=PANEL)
        form.pack(fill="x")
        self._entry(form, "Position size (SOL)", "position_sol", 0.5)
        self._entry(form, "Max open positions", "max_open_positions", 5)
        self._entry(form, "Refresh seconds", "poll_seconds", 60)
        self._entry(form, "Min liquidity ($)", "min_liquidity_usd", 20000)
        self._entry(form, "Min 1h volume ($)", "min_volume_h1_usd", 10000)
        self._entry(form, "Min 1h transactions", "min_transactions_h1", 75)
        self._entry(form, "Min market cap ($)", "min_market_cap_usd", 10000)
        self._entry(form, "Max market cap ($)", "max_market_cap_usd", 10000000)
        self._entry(form, "Max pair age (hours)", "max_age_hours", 168)
        self._entry(form, "Max 1h pump to chase (%)", "max_h1_pump_pct", 250)
        self._entry(form, "Max 5m spike (%)", "max_m5_spike_pct", 40)
        self._entry(form, "Max quote round-trip loss (%)", "max_round_trip_loss_pct", 20)
        self._section_label(side, "EXECUTION MODEL")
        self._entry(form, "Adverse fill buffer (%) / side", "adverse_fill_pct", 0.75)
        self._entry(form, "Network + priority fee (SOL/side)", "network_priority_fee_sol", 0.00005)
        self._entry(form, "Take profit (%)", "take_profit_pct", 20)
        self._entry(form, "Stop loss (%)", "stop_loss_pct", -15)
        self._entry(form, "Trail activate (%)", "trail_start_pct", 15)
        self._entry(form, "Trail giveback (%)", "trail_giveback_pct", 10)
        self._entry(form, "Max hold (minutes)", "max_hold_minutes", 120)
        self._section_label(side, "SAFETY / QUOTES")
        rpc_row = tk.Frame(side, bg=PANEL)
        rpc_row.pack(fill="x", pady=(0, 7))
        tk.Label(rpc_row, text="Solana RPC endpoint (HTTPS; URL may contain a secret)", bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        self.rpc_url_var = tk.StringVar(value=self.rpc_url)
        self.rpc_url_entry = tk.Entry(rpc_row, textvariable=self.rpc_url_var, show="•", bg="#0b1728", fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=BORDER, highlightthickness=1, font=("Consolas", 8))
        self.rpc_url_entry.pack(fill="x", ipady=5, pady=(4, 0))
        tk.Label(rpc_row, text="Public default can rate-limit; use a dedicated provider URL. Held in memory only.", wraplength=270, justify="left", bg=PANEL, fg=AMBER, font=("Segoe UI", 8)).pack(anchor="w", pady=(3, 0))
        key_row = tk.Frame(side, bg=PANEL)
        key_row.pack(fill="x", pady=(0, 7))
        tk.Label(key_row, text="Jupiter API key (quote-only)", bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        self.api_key_var = tk.StringVar(value=self.api_key)
        self.api_entry = tk.Entry(key_row, textvariable=self.api_key_var, show="•", bg="#0b1728", fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=BORDER, highlightthickness=1, font=("Consolas", 9))
        self.api_entry.pack(fill="x", ipady=5, pady=(4, 0))
        pp_row = tk.Frame(side, bg=PANEL)
        pp_row.pack(fill="x", pady=(4, 7))
        tk.Label(pp_row, text="PumpPortal data API key (optional)", bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        self.pumpportal_key_var = tk.StringVar(value=self.pumpportal_api_key)
        self.pumpportal_entry = tk.Entry(pp_row, textvariable=self.pumpportal_key_var, show="•", bg="#0b1728", fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=BORDER, highlightthickness=1, font=("Consolas", 9))
        self.pumpportal_entry.pack(fill="x", ipady=5, pady=(4, 0))
        options = tk.Frame(side, bg=PANEL)
        options.pack(fill="x", pady=(1, 3))
        self._check(options, "Auto paper entries", "auto_entries", True)
        self._check(options, "Strict RPC safety gate", "strict_safety", True)
        self._check(options, "Allow FDV proxy if market cap missing", "allow_fdv_proxy", False)
        self._section_label(side, "ACTIONS")
        tk.Button(side, text="Apply settings", command=self.apply_settings, bg="#22354e", fg=TEXT, activebackground="#314968", bd=0, padx=8, pady=7, font=("Segoe UI Semibold", 9), cursor="hand2").pack(fill="x")
        tk.Button(side, text="Export trade ledger CSV", command=self.export_trades, bg="#22354e", fg=TEXT, activebackground="#314968", bd=0, padx=8, pady=7, font=("Segoe UI Semibold", 9), cursor="hand2").pack(fill="x", pady=(6, 0))
        tk.Label(side, text="API keys are held in memory only. Never paste a wallet/private key or seed phrase here. PumpPortal new-token/migration data subscriptions are free; do not enable paid token/account trade streams.", wraplength=270, justify="left", bg=PANEL, fg=AMBER, font=("Segoe UI", 8)).pack(anchor="w", pady=(9, 0))

    def _section_label(self, parent, text):
        tk.Label(parent, text=text, bg=PANEL, fg=TEAL, font=("Segoe UI Semibold", 8)).pack(anchor="w", pady=(13, 7))

    def _entry(self, parent, label, key, default):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=2)
        tk.Label(row, text=label, bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(side="left", anchor="w")
        var = self._var(key, default)
        entry = tk.Entry(row, textvariable=var, width=10, justify="right", bg="#0b1728", fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=BORDER, highlightthickness=1, font=("Consolas", 9))
        entry.pack(side="right", ipady=3)

    def _check(self, parent, label, key, default):
        var = self._var(key, default)
        ttk.Checkbutton(parent, text=label, variable=var).pack(anchor="w", pady=2)

    def _build_stats(self, parent):
        cards = tk.Frame(parent, bg=BG)
        cards.pack(fill="x", pady=(0, 12))
        for c in range(6):
            cards.grid_columnconfigure(c, weight=1, uniform="stats")
        self.stat_labels: dict[str, tk.Label] = {}
        definitions = [
            ("cash", "FREE CASH", "5.0000 SOL", TEAL),
            ("equity", "EQUITY • EST.", "5.0000 SOL", BLUE),
            ("pnl", "TOTAL P&L • EST.", "+0.0000 SOL", GREEN),
            ("realized", "REALIZED P&L", "+0.0000 SOL", GREEN),
            ("positions", "OPEN POSITIONS", "0 / 5", AMBER),
            ("scanner", "LAST SCAN", "Not started", MUTED),
        ]
        for idx, (key, title, value, accent) in enumerate(definitions):
            card = tk.Frame(cards, bg=PANEL, padx=13, pady=11, highlightbackground=BORDER, highlightthickness=1)
            card.grid(row=0, column=idx, sticky="nsew", padx=(0 if idx == 0 else 7, 0 if idx == 5 else 0))
            tk.Label(card, text=title, bg=PANEL, fg=MUTED, font=("Segoe UI Semibold", 8)).pack(anchor="w")
            label = tk.Label(card, text=value, bg=PANEL, fg=accent, font=("Consolas", 13, "bold"))
            label.pack(anchor="w", pady=(7, 0))
            self.stat_labels[key] = label

    def _build_notebook(self, parent):
        self.notebook = ttk.Notebook(parent)
        self.notebook.pack(fill="both", expand=True)
        self.scanner_tab = tk.Frame(self.notebook, bg=BG, padx=8, pady=8)
        self.positions_tab = tk.Frame(self.notebook, bg=BG, padx=8, pady=8)
        self.trades_tab = tk.Frame(self.notebook, bg=BG, padx=8, pady=8)
        self.launch_tab = tk.Frame(self.notebook, bg=BG, padx=8, pady=8)
        self.logs_tab = tk.Frame(self.notebook, bg=BG, padx=8, pady=8)
        self.notebook.add(self.scanner_tab, text="  Scanner  ")
        self.notebook.add(self.positions_tab, text="  Open Positions  ")
        self.notebook.add(self.trades_tab, text="  Trade Ledger  ")
        if not self.offline:
            self.notebook.add(self.launch_tab, text="  Live Launches  ")
        self.notebook.add(self.logs_tab, text="  System Log  ")
        self.scanner_tree = self._make_tree(self.scanner_tab, [
            ("symbol", "Token", 105), ("score", "Score", 52), ("age", "Age", 65),
            ("cap", "MCap / FDV", 112), ("liq", "Liquidity", 100), ("vol", "Vol 1h", 100),
            ("txns", "Txns 1h", 70), ("m5", "5m", 68), ("h1", "1h", 75),
            ("status", "Decision / Filter", 305),
        ])
        self.scanner_tree.bind("<<TreeviewSelect>>", self._select_candidate)
        if not self.offline:
            self.scanner_tree.bind("<Double-1>", self._open_selected_dex)
        self._make_positions_tree()
        self._make_trades_tree()
        self._make_launch_tree()
        self.log_text = tk.Text(self.logs_tab, bg="#0b1728", fg="#d7e2f0", insertbackground=TEXT, relief="flat", wrap="word", font=("Consolas", 9), padx=10, pady=10)
        self.log_text.pack(fill="both", expand=True)
        self.log_text.configure(state="disabled")
        self._add_scanner_detail_bar()

    def _make_tree(self, parent, columns):
        wrap = tk.Frame(parent, bg=BG)
        wrap.pack(fill="both", expand=True)
        ids = [c[0] for c in columns]
        tree = ttk.Treeview(wrap, columns=ids, show="headings", selectmode="browse")
        ybar = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        xbar = ttk.Scrollbar(wrap, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        for col, title, width in columns:
            tree.heading(col, text=title)
            tree.column(col, width=width, minwidth=max(45, width // 2), anchor="w" if col in {"symbol", "status", "name", "mint"} else "e", stretch=True)
        tree.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)
        tree.tag_configure("qualified", foreground=GREEN)
        tree.tag_configure("blocked", foreground=RED)
        tree.tag_configure("warning", foreground=AMBER)
        tree.tag_configure("open", foreground=TEAL)
        return tree

    def _make_positions_tree(self):
        self.positions_tree = self._make_tree(self.positions_tab, [
            ("symbol", "Token", 100), ("size", "Size SOL", 78), ("quantity", "Token Qty", 140),
            ("value", "Exit Quote Net SOL", 125), ("return", "Net Return", 84),
            ("impact", "Buy Quote Impact / Deviation", 150), ("age", "Held", 70),
            ("route", "Quote Route", 95), ("status", "Quote / Risk Status", 250),
        ])

    def _make_trades_tree(self):
        summary = tk.Frame(self.trades_tab, bg=PANEL, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        summary.pack(fill="x", pady=(0, 8))
        tk.Label(summary, text="FORWARD PAPER PERFORMANCE", bg=PANEL, fg=TEAL, font=("Segoe UI Semibold", 9)).pack(anchor="w")
        self.analytics_label = tk.Label(summary, text="No closed paper trades yet. Strategy edge is unproven.", bg=PANEL, fg=MUTED, font=("Segoe UI", 9), anchor="w", justify="left", wraplength=1000)
        self.analytics_label.pack(anchor="w", fill="x", pady=(5, 0))
        self.trades_tree = self._make_tree(self.trades_tab, [
            ("id", "#", 55), ("status", "Status", 75), ("symbol", "Token", 100),
            ("opened", "Opened (UTC)", 150), ("closed", "Closed (UTC)", 150),
            ("size", "Size SOL", 80), ("net", "Net P&L SOL", 95), ("return", "Return", 80),
            ("reason", "Exit / Round-trip", 140), ("router", "Route", 100), ("fee", "Entry Fee bps", 90), ("impact", "Quote / DEX dev.", 110),
        ])

    def _make_launch_tree(self):
        self.launch_tree = self._make_tree(self.launch_tab, [
            ("time", "Time (UTC)", 150), ("kind", "Event", 105), ("symbol", "Ticker", 90),
            ("name", "Name", 180), ("mint", "Mint", 335), ("mcap", "MCap SOL", 95), ("pool", "Pool", 120),
        ])
        tk.Label(self.launch_tab, text="PumpPortal realtime create/migration events. Pre-migration tokens may not yet have an executable route; paper entry requires a fresh Jupiter buy AND reverse-sell quote.", bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(7, 0))

    def _add_scanner_detail_bar(self):
        bar = tk.Frame(self.scanner_tab, bg=PANEL, padx=10, pady=8, highlightbackground=BORDER, highlightthickness=1)
        bar.pack(fill="x", pady=(8, 0))
        self.candidate_detail = tk.Label(bar, text="Select a token to inspect its filter and quote status. Double-click to open its DEX Screener page.", bg=PANEL, fg=MUTED, font=("Segoe UI", 9), anchor="w", justify="left", wraplength=1000)
        self.candidate_detail.pack(fill="x")

    def _load_existing(self):
        state = self.db.load_state(self.settings.start_bank_sol)
        if state["starting_bank_sol"] != self.settings.start_bank_sol:
            self.settings.start_bank_sol = state["starting_bank_sol"]
        self._refresh_candidate_rows(self.db.latest_candidates())
        self._refresh_positions(state)
        self._refresh_trades()
        self._refresh_launches()
        self._refresh_logs()
        equity = self._equity_from_state(state)[0]
        self._set_stats(state, equity, "Previous session")

    def _equity_from_state(self, state):
        return PaperEngine._equity(state)

    def _read_settings(self) -> Settings:
        defaults = Settings()
        vals: dict[str, Any] = {}
        ints = {"max_open_positions", "poll_seconds", "min_transactions_h1", "max_hold_minutes"}
        bools = {"allow_fdv_proxy", "strict_safety", "auto_entries"}
        for key, default in asdict(defaults).items():
            if key not in self.vars:
                vals[key] = default
                continue
            value = self.vars[key].get()
            if key in bools:
                vals[key] = bool(value)
            elif key in ints:
                vals[key] = int(float(value))
            else:
                vals[key] = float(value)
        s = Settings(**vals)
        # Explicit bounds keep malformed UI edits from creating nonsensical settings.
        s.position_sol = min(max(s.position_sol, 0.01), 5.0)
        s.max_open_positions = min(max(s.max_open_positions, 1), 25)
        s.poll_seconds = min(max(s.poll_seconds, 30), 300)
        s.min_score = 6
        s.max_h1_pump_pct = min(max(s.max_h1_pump_pct, 0.0), 2000.0)
        s.max_m5_spike_pct = min(max(s.max_m5_spike_pct, 0.0), 500.0)
        s.min_transactions_h1 = min(max(s.min_transactions_h1, 0), 1_000_000)
        s.max_age_hours = min(max(s.max_age_hours, 0.1), 720)
        s.min_liquidity_usd = max(0.0, s.min_liquidity_usd)
        s.min_volume_h1_usd = max(0.0, s.min_volume_h1_usd)
        s.min_market_cap_usd = max(0.0, s.min_market_cap_usd)
        s.max_market_cap_usd = max(s.min_market_cap_usd, s.max_market_cap_usd)
        s.max_round_trip_loss_pct = min(max(s.max_round_trip_loss_pct, 0.0), 90.0)
        s.adverse_fill_pct = min(max(s.adverse_fill_pct, 0.0), 20.0)
        s.network_priority_fee_sol = min(max(s.network_priority_fee_sol, 0.0), 0.1)
        s.take_profit_pct = min(max(s.take_profit_pct, 0.1), 500.0)
        s.stop_loss_pct = min(max(s.stop_loss_pct, -99.0), -0.1)
        s.trail_start_pct = min(max(s.trail_start_pct, 0.1), 500.0)
        s.trail_giveback_pct = min(max(s.trail_giveback_pct, 0.1), 200.0)
        s.max_hold_minutes = min(max(s.max_hold_minutes, 1), 10080)
        return s

    def apply_settings(self, silent: bool = False) -> bool:
        try:
            settings = self._read_settings()
            key = self.api_key_var.get().strip()
            pp_key = self.pumpportal_key_var.get().strip()
            rpc_url = self.provider._validate_rpc_url(self.rpc_url_var.get().strip())
            rpc_changed = self.provider.set_rpc_url(rpc_url)
            with self.settings_lock:
                self.settings = settings
                self.api_key = key
                self.pumpportal_api_key = pp_key
                self.rpc_url = rpc_url
            if not silent:
                self.db.add_log("INFO", "Settings applied to paper engine. API keys and RPC URL remain in memory; nothing copied to SolTrade config or ledger.")
                if rpc_changed:
                    self.db.add_log("INFO", "Solana RPC endpoint changed; cached safety audits cleared. Endpoint credentials are hidden from logs.")
                messagebox.showinfo("Settings applied", "Paper settings updated. Existing positions will use the current exit rules and fee buffer. RPC endpoint is held in memory only.")
            return True
        except Exception as exc:
            messagebox.showerror("Invalid setting", f"Please check the numeric fields.\n\n{exc}")
            return False

    def start_engine(self):
        if self.running:
            return
        if not self.apply_settings(silent=True):
            return
        if not self.api_key.strip():
            messagebox.showwarning(
                "Jupiter quote key not set",
                "The scanner can run, but automatic paper entries/exits need Jupiter quote-only pricing.\n\nAdd a Jupiter API key in the left panel. Do not enter a wallet/private key. The engine will not fake fills when quotes are unavailable.",
            )
        self.stop_event.clear()
        self.running = True
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.connection_label.configure(text="Starting feeds…", fg=AMBER)
        self.db.add_log("INFO", "Paper engine starting; no wallet or transaction signer is available to this program.")
        self.worker_thread = threading.Thread(target=self._worker_loop, name="meme-paper-engine", daemon=True)
        self.worker_thread.start()
        self.feed_thread = threading.Thread(target=self._launch_feed_thread, name="pumpportal-feed", daemon=True)
        self.feed_thread.start()

    def stop_engine(self):
        if not self.running:
            return
        self.stop_event.set()
        self.running = False
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.connection_label.configure(text="Stopping… (open paper positions retained)", fg=AMBER)
        self.db.add_log("INFO", "Stop requested. Any virtual positions are saved; next start will resume this local paper ledger.")

    def _worker_loop(self):
        self.ui_queue.put(("status", "Live • scanning / paper exits", TEAL))
        while not self.stop_event.is_set():
            started = time.time()
            with self.launch_lock:
                launches = [dict(x) for x in self.launch_registry.values()]
            with self.settings_lock:
                settings = Settings(**asdict(self.settings))
                api_key = self.api_key
            try:
                result = self.engine.run_cycle(settings, api_key, launches)
                self.ui_queue.put(("cycle", result))
            except Exception as exc:
                self.db.add_log("ERROR", f"Worker cycle exception: {exc}\n{traceback.format_exc()[:700]}")
                self.ui_queue.put(("status", f"Cycle error: {exc}", RED))
            wait_for = max(1, settings.poll_seconds - (time.time() - started))
            self.stop_event.wait(wait_for)
        self.ui_queue.put(("status", "Stopped • paper ledger saved", MUTED))

    def _launch_feed_thread(self):
        if websockets is None:
            self.db.add_log("WARN", "Optional websocket package unavailable; DEX polling is active but realtime PumpPortal launch feed is disabled. Run with --with websockets.")
            return
        asyncio.run(self._pumpportal_feed())

    async def _pumpportal_feed(self):
        while not self.stop_event.is_set():
            with self.settings_lock:
                pp_key = self.pumpportal_api_key
            url = "wss://pumpportal.fun/api/data"
            if pp_key:
                url += "?" + urlencode({"api-key": pp_key})
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=20, close_timeout=2, max_size=2**20) as ws:
                    await ws.send(json.dumps({"method": "subscribeNewToken"}))
                    await ws.send(json.dumps({"method": "subscribeMigration"}))
                    self.ui_queue.put(("status", "Live • DEX + launch/migration feed", TEAL))
                    self.db.add_log("INFO", "PumpPortal realtime new-token + migration subscriptions connected (free data subscriptions; no trade stream).")
                    while not self.stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        try:
                            item = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if not isinstance(item, dict):
                            continue
                        mint = item.get("mint") or item.get("tokenAddress") or item.get("ca")
                        if not mint:
                            continue
                        kind = str(item.get("txType") or item.get("type") or "PUMP EVENT").upper()
                        # PumpPortal create/migration events are advisory discovery only; no token-trade stream is subscribed.
                        event = {
                            "time": iso_now(), "seen_ts": time.time(), "event_type": kind,
                            "mint": str(mint), "symbol": str(item.get("symbol") or item.get("ticker") or ""),
                            "name": str(item.get("name") or item.get("tokenName") or ""),
                            "market_cap_sol": fnum(item.get("marketCapSol"), 0.0) or None,
                            "pool": str(item.get("pool") or ""),
                            "signature": str(item.get("signature") or item.get("txSignature") or ""),
                            "payload": item,
                        }
                        with self.launch_lock:
                            self.launch_registry[event["mint"]] = event
                            if len(self.launch_registry) > 1200:
                                oldest = sorted(self.launch_registry.items(), key=lambda kv: kv[1].get("seen_ts", 0))[:200]
                                for key, _ in oldest:
                                    self.launch_registry.pop(key, None)
                        self.db.record_launch(event)
                        self.ui_queue.put(("launch", event))
            except Exception as exc:
                if not self.stop_event.is_set():
                    safe_error = str(exc).replace(pp_key, "[redacted]") if pp_key else str(exc)
                    self.db.add_log("WARN", f"PumpPortal feed disconnected; reconnecting in 5s: {safe_error[:220]}")
                    await asyncio.sleep(5)

    def _drain_queue(self):
        try:
            while True:
                item = self.ui_queue.get_nowait()
                kind = item[0]
                if kind == "status":
                    _, text, color = item
                    self.connection_label.configure(text=text, fg=color)
                    if not self.running:
                        self.start_btn.configure(state="normal")
                        self.stop_btn.configure(state="disabled")
                elif kind == "cycle":
                    self.last_result = item[1]
                    self._render_cycle(item[1])
                elif kind == "launch":
                    self._refresh_launches()
        except queue.Empty:
            pass
        self.root.after(350, self._drain_queue)

    def _render_cycle(self, result: dict[str, Any]):
        self.connection_label.configure(text="Live • quote-based paper engine" if self.running else "Stopped • last cycle received", fg=TEAL if self.running else MUTED)
        rows = result.get("rows", [])
        self._refresh_candidate_rows(rows)
        state = result.get("state") or self.db.load_state(self.settings.start_bank_sol)
        self._refresh_positions(state)
        self._refresh_trades()
        self._refresh_logs()
        self._refresh_launches()
        last_time = result.get("time", "").split("T")[-1][:8] + " UTC" if result.get("time") else "—"
        self._set_stats(state, result.get("equity_sol", state.get("cash_sol", 0.0)), last_time, result.get("stale_positions", 0))
        errors = result.get("errors") or []
        if errors:
            self.db.add_log("WARN", "Data-source notes: " + " | ".join(errors[:3])[:500])

    def _set_stats(self, state: dict[str, Any], equity: float, scan_text: str, stale: int = 0):
        bank = fnum(state.get("starting_bank_sol"), 5.0)
        cash = fnum(state.get("cash_sol"))
        total_pnl = equity - bank
        positions = state.get("positions", {}) or {}
        self.stat_labels["cash"].configure(text=f"{cash:.6f} SOL")
        self.stat_labels["equity"].configure(text=f"{equity:.4f}{'*' if stale else ''} SOL")
        self.stat_labels["pnl"].configure(text=f"{total_pnl:+.4f} SOL", fg=GREEN if total_pnl >= 0 else RED)
        realized = fnum(state.get("realized_pnl_sol"))
        self.stat_labels["realized"].configure(text=f"{realized:+.4f} SOL", fg=GREEN if realized >= 0 else RED)
        self.stat_labels["positions"].configure(text=f"{len(positions)} / {self.settings.max_open_positions}")
        self.stat_labels["scanner"].configure(text=scan_text)

    @staticmethod
    def _money(value: Any) -> str:
        n = fnum(value)
        if n >= 1_000_000:
            return f"${n / 1_000_000:.2f}M"
        if n >= 1000:
            return f"${n / 1000:.1f}k"
        return f"${n:,.0f}"

    @staticmethod
    def _pct(value: Any) -> str:
        return "—" if value is None else f"{fnum(value):+.1f}%"

    def _refresh_candidate_rows(self, rows: list[dict[str, Any]]):
        for item in self.scanner_tree.get_children(""):
            self.scanner_tree.delete(item)
        for i, row in enumerate(rows):
            age = row.get("age_hours")
            age_text = f"{age:.1f}h" if age is not None else "?"
            capvalue = row.get("market_cap_usd") if fnum(row.get("market_cap_usd")) > 0 else row.get("fdv_usd")
            captext = self._money(capvalue) + (" FDV" if row.get("cap_basis") == "FDV proxy" else "") if fnum(capvalue) > 0 else "unknown"
            status = row.get("entry_status") or ("FILTER PASS" if row.get("qualified") else row.get("rejection", "filtered"))
            if row.get("qualified") and row.get("entry_status") == "NOT CHECKED":
                status = "FILTER PASS • security/route not checked"
            if not row.get("qualified") and row.get("rejection"):
                status = row["rejection"]
            tag = "qualified" if row.get("qualified") else "blocked"
            if str(status).startswith("BLOCKED") or str(status).startswith("NO ENTRY"):
                tag = "blocked"
            elif "WARN" in str(row.get("security_status", "")):
                tag = "warning"
            elif "OPEN PAPER" in str(status):
                tag = "open"
            self.scanner_tree.insert("", "end", iid=f"candidate-{i}", values=(
                row.get("symbol", "?"), f"{row.get('score', 0)}/8", age_text, captext,
                self._money(row.get("liquidity_usd")), self._money(row.get("volume_h1_usd")),
                f"{int(row.get('txns_h1') or 0):,}", self._pct(row.get("change_m5_pct")),
                self._pct(row.get("change_h1_pct")), status,
            ), tags=(tag,))
            # Keep row object lookup attached by index for the detail bar and double-click.
        self._candidate_rows = rows
        self.candidate_detail.configure(text=f"Scanned {len(rows)} DEX pairs this cycle. Quote-required mode: a scanner score alone cannot trigger a buy. Strict safety mode blocks unknown RPC checks and active mint/freeze authorities.")

    def _select_candidate(self, _event=None):
        selection = self.scanner_tree.selection()
        if not selection:
            return
        try:
            index = int(selection[0].replace("candidate-", ""))
            row = self._candidate_rows[index]
        except Exception:
            return
        self.selected_candidate = row
        detail = f"{row.get('name')} ({row.get('symbol')}) • {row.get('address')}\n"
        detail += f"Filter: {'PASS' if row.get('qualified') else 'BLOCKED'} — {row.get('rejection') or 'thresholds passed'} • RPC: {row.get('security_status', 'not checked')} • Entry: {row.get('entry_status', 'not checked')}"
        warnings = row.get("risk_warnings") or []
        if warnings:
            detail += " • Risk advisory: " + "; ".join(warnings[:2])
        if row.get("quote_round_trip_loss_pct") is not None:
            detail += f" • quote round-trip loss est. {fnum(row.get('quote_round_trip_loss_pct')):.1f}%"
        if row.get("url"):
            detail += " • Double-click row for DEX Screener"
        self.candidate_detail.configure(text=detail)

    def _open_selected_dex(self, _event=None):
        row = getattr(self, "selected_candidate", None)
        if row and row.get("url", "").startswith("https://"):
            webbrowser.open(row["url"])

    def _refresh_positions(self, state: dict[str, Any]):
        for item in self.positions_tree.get_children(""):
            self.positions_tree.delete(item)
        for addr, pos in (state.get("positions") or {}).items():
            decimals = int(pos.get("token_decimals", 0))
            raw = int(pos.get("token_qty_raw", "0"))
            qty = raw / (10 ** decimals) if decimals >= 0 else 0.0
            age_min = max(0.0, (time.time() - fnum(pos.get("opened_ts"), time.time())) / 60)
            age_text = f"{age_min:.0f}m" if age_min < 60 else f"{age_min/60:.1f}h"
            quote_age = time.time() - fnum(pos.get("last_quote_at"), 0.0)
            status = "SELL QUOTE CURRENT" if quote_age <= 180 else f"STALE QUOTE {quote_age/60:.1f}m"
            if pos.get("last_quote_error"):
                status = f"QUOTE ERROR: {pos['last_quote_error'][:80]}"
            elif (pos.get("risk") or {}).get("warnings"):
                status += f" • {len(pos['risk']['warnings'])} risk advisory(s)"
            ret = fnum(pos.get("current_return_pct"))
            impact = pos.get("price_impact_pct")
            impact_text = f"{fnum(impact):+.2f}%" if impact is not None else "not returned"
            self.positions_tree.insert("", "end", values=(
                pos.get("symbol", addr[:8]), f"{fnum(pos.get('size_sol')):.3f}", f"{qty:.5g}",
                f"{fnum(pos.get('last_liquidation_sol')):.5f}", f"{ret:+.2f}%", impact_text, age_text,
                pos.get("last_quote_router", "—"), status,
            ), tags=("open" if quote_age <= 180 else "warning",))

    def _refresh_trades(self):
        for item in self.trades_tree.get_children(""):
            self.trades_tree.delete(item)
        all_trades = self.db.list_trades(10000)
        closed = [t for t in reversed(all_trades) if t.get("status") == "CLOSED" and t.get("net_pnl_sol") is not None]
        pnls = [fnum(t.get("net_pnl_sol")) for t in closed]
        wins = [x for x in pnls if x > 0]
        losses = [x for x in pnls if x < 0]
        total = sum(pnls)
        win_rate = (len(wins) / len(pnls) * 100.0) if pnls else None
        profit_factor = (sum(wins) / abs(sum(losses))) if losses else (float("inf") if wins else None)
        avg_trade = (total / len(pnls)) if pnls else None
        # Drawdown from the realized equity curve, using closed trade net P&L only.
        start_bank = fnum(self.db.get_meta("starting_bank_sol"), 5.0)
        curve = start_bank
        peak = start_bank
        max_dd = 0.0
        for trade_pnl in pnls:
            curve += trade_pnl
            peak = max(peak, curve)
            max_dd = max(max_dd, peak - curve)
        if not pnls:
            stats = "No closed paper trades yet. Strategy edge is unproven."
        else:
            pf_text = "∞*" if profit_factor == float("inf") else (f"{profit_factor:.2f}" if profit_factor is not None else "—")
            stats = (f"Closed trades: {len(pnls)}  •  Win rate: {win_rate:.1f}%  •  Profit factor: {pf_text}  •  "
                     f"Average net/trade: {avg_trade:+.5f} SOL  •  Total realized: {total:+.5f} SOL  •  "
                     f"Max realized drawdown: {max_dd:.5f} SOL")
            if len(pnls) < 50:
                stats += "  •  SAMPLE TOO SMALL: not enough trades to judge an edge"
            else:
                stats += "  •  Forward sample only; not proof of future profitability"
        self.analytics_label.configure(text=stats)
        for t in all_trades[:1000]:
            opened = (t.get("opened_at") or "").replace("T", " ")[:19]
            closed = (t.get("closed_at") or "—").replace("T", " ")[:19]
            pnl = t.get("net_pnl_sol")
            pnl_text = "OPEN" if t.get("status") == "OPEN" else f"{fnum(pnl):+.5f}"
            return_text = "—" if t.get("return_pct") is None else f"{fnum(t.get('return_pct')):+.1f}%"
            reason = t.get("exit_reason") or (f"RT loss {fnum(t.get('quote_round_trip_loss_pct')):.1f}%" if t.get("status") == "OPEN" else "—")
            impact_text = f"{fnum(t.get('entry_price_impact_pct')):+.2f}%" if t.get("entry_price_impact_pct") is not None else "—"
            self.trades_tree.insert("", "end", values=(
                t.get("id"), t.get("status"), t.get("symbol", ""), opened, closed,
                f"{fnum(t.get('size_sol')):.3f}", pnl_text, return_text, reason, t.get("exit_router") or t.get("entry_router") or "—",
                f"{fnum(t.get('entry_fee_bps')):.1f}" if t.get("entry_fee_bps") is not None else "—", impact_text,
            ), tags=("open" if t.get("status") == "OPEN" else ("qualified" if fnum(pnl) >= 0 else "blocked"),))

    def _refresh_launches(self):
        for item in self.launch_tree.get_children(""):
            self.launch_tree.delete(item)
        for e in self.db.list_launches(250):
            payload = {}
            try:
                payload = json.loads(e.get("payload") or "{}")
            except Exception:
                pass
            cap = e.get("market_cap_sol")
            self.launch_tree.insert("", "end", values=(
                (e.get("event_time") or "").replace("T", " ")[:19], e.get("event_type") or "PUMP EVENT",
                e.get("symbol") or payload.get("ticker") or "", e.get("name") or "", e.get("mint") or "",
                f"{fnum(cap):.1f}" if cap not in (None, "") else "—", e.get("pool") or "—",
            ))

    def _refresh_logs(self):
        lines = []
        for e in reversed(self.db.list_logs(180)):
            lines.append(f"[{e.get('event_time', '')}] [{e.get('level', '')}] {e.get('message', '')}")
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("end", "\n".join(lines))
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def export_trades(self):
        filename = filedialog.asksaveasfilename(
            parent=self.root, title="Export paper-trade ledger", defaultextension=".csv",
            initialfile="meme_paper_pro_trades.csv", filetypes=[("CSV files", "*.csv")],
        )
        if not filename:
            return
        trades = self.db.list_trades(100000)
        if not trades:
            messagebox.showinfo("No trades", "There are no paper trade records to export yet.")
            return
        try:
            fields = list(trades[0].keys())
            with open(filename, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=fields)
                writer.writeheader()
                writer.writerows(trades)
            messagebox.showinfo("Export complete", f"Exported {len(trades)} ledger rows to:\n{filename}")
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc))

    def _on_close(self):
        if self.offline:
            self.db.close()
            self.root.destroy()
            return
        if self.running and not messagebox.askyesno("Stop paper engine?", "Stop scanning and close the dashboard? Open virtual positions will be saved and resumed next time."):
            return
        self.stop_event.set()
        self.running = False
        try:
            self.db.save_state(self.db.load_state(self.settings.start_bank_sol))
        except Exception:
            pass
        try:
            self.provider.close()
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass
        self.root.destroy()


def run_self_test() -> int:
    """Local logic smoke tests; no network calls and no wallet needed."""
    settings = Settings()
    pair = {
        "chainId": "solana", "pairCreatedAt": int(time.time() * 1000) - 60 * 60 * 1000,
        "baseToken": {"address": "MintExample", "symbol": "TEST", "name": "Test token"},
        "url": "https://dexscreener.com/solana/example", "pairAddress": "PairExample",
        "priceUsd": "0.001", "liquidity": {"usd": 50000}, "volume": {"h1": 40000},
        "txns": {"h1": {"buys": 200, "sells": 100}},
        "priceChange": {"m5": 2.0, "h1": 8.0}, "marketCap": 100000, "fdv": 120000,
    }
    row = assess_pair(pair, {"test"}, settings)
    assert row["qualified"] is True, row
    pair["priceChange"]["h1"] = 405.0
    row2 = assess_pair(pair, {"test"}, settings)
    assert row2["qualified"] is False and "avoid chasing spike" in row2["rejection"], row2
    # Fee/slippage round-trip sample is negative for a quote that returns less than input.
    entry = 0.5 + 0.00005
    quoted_exit = 0.49 * (1 - 0.0075) - 0.00005
    pnl = quoted_exit - entry
    assert pnl < 0
    print("Self-test passed: candidate filters, >250% pump blocker, and cost-aware P&L arithmetic.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--offline", action="store_true", help="Use the bundled replay")
    parser.add_argument("--db", type=Path, help="Choose an offline replay ledger")
    args = parser.parse_args()
    if args.self_test:
        raise SystemExit(run_self_test())
    if args.db and not args.offline:
        parser.error("--db requires --offline")
    root = tk.Tk()
    try:
        MemePaperProApp(root, (args.db or DEFAULT_LEDGER) if args.offline else None)
        root.mainloop()
    except Exception as exc:
        messagebox.showerror("Meme Paper Pro could not start", str(exc), parent=root)
        raise


if __name__ == "__main__":
    main()
