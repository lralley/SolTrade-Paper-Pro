# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to assist with this refactor of the v1.1 code.
"""SQLite paper-trading ledger and state persistence."""
from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any
from soltrade.common import fnum, iso_now, jdump


class Database:
    """Small local SQLite ledger; safe to read from the GUI and worker threads."""

    def __init__(self, path: Path):
        self.batch_active = False
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), timeout=20, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS candidate_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    address TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_candidates_cycle ON candidate_snapshots(cycle_id, id);
                CREATE TABLE IF NOT EXISTS paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status TEXT NOT NULL,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT,
                    symbol TEXT,
                    name TEXT,
                    address TEXT NOT NULL,
                    size_sol REAL NOT NULL,
                    token_quantity TEXT,
                    token_decimals INTEGER,
                    entry_price_usd REAL,
                    exit_price_usd REAL,
                    entry_fee_sol REAL DEFAULT 0,
                    exit_fee_sol REAL DEFAULT 0,
                    entry_quote_sol REAL,
                    exit_quote_sol REAL,
                    entry_slippage_pct REAL,
                    exit_slippage_pct REAL,
                    entry_router TEXT,
                    exit_router TEXT,
                    entry_fee_bps REAL,
                    exit_fee_bps REAL,
                    quote_round_trip_loss_pct REAL,
                    gross_pnl_sol REAL,
                    net_pnl_sol REAL,
                    return_pct REAL,
                    exit_reason TEXT,
                    dex_url TEXT,
                    risk_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_trades_status ON paper_trades(status, id DESC);
                CREATE TABLE IF NOT EXISTS launch_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_time TEXT NOT NULL,
                    event_type TEXT,
                    mint TEXT,
                    symbol TEXT,
                    name TEXT,
                    market_cap_sol REAL,
                    pool TEXT,
                    signature TEXT,
                    payload TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_launches_id ON launch_events(id DESC);
                CREATE TABLE IF NOT EXISTS app_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_time TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_id ON app_events(id DESC);
                """
            )
            self._commit()
            # Forward-compatible schema check for previous paper-only releases.
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
            if "entry_price_impact_pct" not in cols:
                self.conn.execute("ALTER TABLE paper_trades ADD COLUMN entry_price_impact_pct REAL")
                self._commit()
        if self.get_meta("starting_bank_sol") is None:
            self.set_meta("starting_bank_sol", 5.0)
            self.set_meta("cash_sol", 5.0)
            self.set_meta("realized_pnl_sol", 0.0)
            self.set_meta("positions", {})
            self.set_meta("recent_exits", {})
            self.set_meta("equity_peak_sol", 5.0)

    def _commit(self):
        if not self.batch_active:
            self.conn.commit()

    @contextmanager
    def transaction(self):
        """Commit all ledger changes and the replay cursor as one unit."""
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            self.batch_active = True
            try:
                yield
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise
            finally:
                self.batch_active = False

    def close(self):
        with self.lock:
            self.conn.close()

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self.lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return default

    def set_meta(self, key: str, value: Any):
        with self.lock:
            self.conn.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, jdump(value)),
            )
            self._commit()

    def load_state(self, requested_start_bank: float) -> dict[str, Any]:
        bank = self.get_meta("starting_bank_sol")
        if bank is None:
            bank = requested_start_bank
            self.set_meta("starting_bank_sol", bank)
            self.set_meta("cash_sol", bank)
            self.set_meta("realized_pnl_sol", 0.0)
            self.set_meta("positions", {})
            self.set_meta("recent_exits", {})
            self.set_meta("equity_peak_sol", bank)
        return {
            "starting_bank_sol": fnum(bank, requested_start_bank),
            "cash_sol": fnum(self.get_meta("cash_sol"), fnum(bank, requested_start_bank)),
            "realized_pnl_sol": fnum(self.get_meta("realized_pnl_sol"), 0.0),
            "positions": self.get_meta("positions", {}) or {},
            "recent_exits": self.get_meta("recent_exits", {}) or {},
            "equity_peak_sol": fnum(self.get_meta("equity_peak_sol"), fnum(bank, requested_start_bank)),
        }

    def save_state(self, state: dict[str, Any]):
        for key in ("starting_bank_sol", "cash_sol", "realized_pnl_sol", "positions", "recent_exits", "equity_peak_sol"):
            self.set_meta(key, state.get(key))

    def add_log(self, level: str, message: str):
        clean = str(message).replace("\x00", "")[:1500]
        with self.lock:
            self.conn.execute(
                "INSERT INTO app_events(event_time,level,message) VALUES(?,?,?)",
                (iso_now(), level.upper(), clean),
            )
            self.conn.execute("DELETE FROM app_events WHERE id < (SELECT COALESCE(MAX(id),0)-2000 FROM app_events)")
            self._commit()
        try:
            with self.path.with_suffix(".log").open("a", encoding="utf-8") as stream:
                stream.write(f"[{iso_now()}] [{level.upper()}] {clean}\n")
        except OSError:
            pass

    def record_launch(self, event: dict[str, Any]):
        with self.lock:
            self.conn.execute(
                "INSERT INTO launch_events(event_time,event_type,mint,symbol,name,market_cap_sol,pool,signature,payload) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    event.get("time", iso_now()), event.get("event_type", "PUMP EVENT"),
                    event.get("mint", ""), event.get("symbol", ""), event.get("name", ""),
                    event.get("market_cap_sol"), event.get("pool", ""), event.get("signature", ""), jdump(event),
                ),
            )
            self.conn.execute("DELETE FROM launch_events WHERE id < (SELECT COALESCE(MAX(id),0)-3000 FROM launch_events)")
            self._commit()

    def save_candidates(self, cycle_id: str, rows: list[dict[str, Any]]):
        stamp = iso_now()
        with self.lock:
            self.conn.executemany(
                "INSERT INTO candidate_snapshots(cycle_id,captured_at,address,payload) VALUES(?,?,?,?)",
                [(cycle_id, stamp, r.get("address", ""), jdump(r)) for r in rows],
            )
            # Keep a rolling cap on scanner history so the local ledger stays bounded.
            self.conn.execute("DELETE FROM candidate_snapshots WHERE id < (SELECT COALESCE(MAX(id),0)-250000 FROM candidate_snapshots)")
            self._commit()

    def latest_candidates(self) -> list[dict[str, Any]]:
        with self.lock:
            latest = self.conn.execute("SELECT cycle_id FROM candidate_snapshots ORDER BY id DESC LIMIT 1").fetchone()
            if not latest:
                return []
            rows = self.conn.execute(
                "SELECT payload FROM candidate_snapshots WHERE cycle_id=? ORDER BY id ASC",
                (latest["cycle_id"],),
            ).fetchall()
        out = []
        for row in rows:
            try:
                out.append(json.loads(row["payload"]))
            except Exception:
                continue
        return out

    def create_trade(self, row: dict[str, Any], pos: dict[str, Any]) -> int:
        risk = pos.get("risk", {})
        with self.lock:
            cur = self.conn.execute(
                """INSERT INTO paper_trades(
                    status,opened_at,symbol,name,address,size_sol,token_quantity,token_decimals,
                    entry_price_usd,entry_fee_sol,entry_quote_sol,entry_slippage_pct,entry_router,
                    entry_fee_bps,quote_round_trip_loss_pct,entry_price_impact_pct,dex_url,risk_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "OPEN", pos["opened_at"], row.get("symbol", ""), row.get("name", ""),
                    row["address"], pos["size_sol"], str(pos["token_qty_raw"]), pos["token_decimals"],
                    fnum(row.get("price_usd")), pos["entry_fee_sol"], pos["size_sol"],
                    pos["entry_slippage_pct"], pos.get("entry_router", ""),
                    fnum(pos.get("entry_fee_bps")), fnum(pos.get("round_trip_loss_pct")),
                    pos.get("price_impact_pct"), row.get("url", ""), jdump(risk),
                ),
            )
            self._commit()
            return int(cur.lastrowid)

    def close_trade(self, pos: dict[str, Any], row: dict[str, Any], exit_quote_sol: float,
                    exit_fee_sol: float, raw_exit_quote_sol: float, net_pnl_sol: float,
                    return_pct: float, reason: str, exit_router: str, exit_fee_bps: float):
        with self.lock:
            self.conn.execute(
                """UPDATE paper_trades SET status='CLOSED',closed_at=?,exit_price_usd=?,exit_fee_sol=?,
                    exit_quote_sol=?,exit_slippage_pct=?,exit_router=?,exit_fee_bps=?,gross_pnl_sol=?,
                    net_pnl_sol=?,return_pct=?,exit_reason=? WHERE id=?""",
                (
                    iso_now(), fnum(row.get("price_usd")), exit_fee_sol, raw_exit_quote_sol,
                    pos.get("current_exit_slippage_pct", 0.0), exit_router, exit_fee_bps,
                    raw_exit_quote_sol - pos["size_sol"], net_pnl_sol, return_pct, reason, pos["trade_id"],
                ),
            )
            self._commit()

    def list_trades(self, limit: int = 5000) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM paper_trades ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def list_launches(self, limit: int = 250) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM launch_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def list_logs(self, limit: int = 150) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM app_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]
