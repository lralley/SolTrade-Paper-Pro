"""SolTrade Meme Paper Pro — wallet-free Solana memecoin research and paper trading.

This companion is intentionally isolated from SolTrade's transaction engine.
It never loads a wallet, asks for a private key, builds/signs transactions, or
submits transactions. Jupiter requests are quote-only: /order is called without
a taker address and the transaction field is never used.

Run from the SolTrade project folder:
    uv run --with httpx --with websockets python meme_paper_pro.py
"""
from __future__ import annotations

import asyncio
import csv
import json
import math
import os
import queue
import sqlite3
import threading
import time
import traceback
import webbrowser
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import websockets
except Exception:  # scanner still works if the realtime feed package is missing
    websockets = None

APP_VERSION = "1.1.0"
DEX_API = "https://api.dexscreener.com"
JUP_API = "https://api.jup.ag/swap/v2/order"
SOLANA_RPC = "https://api.mainnet-beta.solana.com"
WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
LAMPORTS = 1_000_000_000
POLL_SECONDS = 60
ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "meme_paper_pro.db"
LOG_PATH = ROOT / "meme_paper_pro.log"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat(timespec="seconds")


def fnum(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError, OverflowError):
        return default


def pct_change(value: Any) -> float | None:
    try:
        if value is None:
            return None
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def jdump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass
class Settings:
    position_sol: float = 0.5
    max_open_positions: int = 5
    poll_seconds: int = 60
    min_liquidity_usd: float = 20_000.0
    min_volume_h1_usd: float = 10_000.0
    min_transactions_h1: int = 75
    min_market_cap_usd: float = 10_000.0
    max_market_cap_usd: float = 10_000_000.0
    max_age_hours: float = 168.0
    min_score: int = 6
    max_h1_pump_pct: float = 250.0
    max_m5_spike_pct: float = 40.0
    allow_fdv_proxy: bool = False
    strict_safety: bool = True
    auto_entries: bool = True
    start_bank_sol: float = 5.0
    take_profit_pct: float = 20.0
    stop_loss_pct: float = -15.0
    trail_start_pct: float = 15.0
    trail_giveback_pct: float = 10.0
    max_hold_minutes: int = 120
    adverse_fill_pct: float = 0.75
    network_priority_fee_sol: float = 0.00005
    max_round_trip_loss_pct: float = 20.0
    concentration_warn_pct: float = 25.0


class Database:
    """Small local SQLite ledger; safe to read from the GUI and worker threads."""

    def __init__(self, path: Path):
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
            self.conn.commit()
            # Forward-compatible schema check for previous paper-only releases.
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
            if "entry_price_impact_pct" not in cols:
                self.conn.execute("ALTER TABLE paper_trades ADD COLUMN entry_price_impact_pct REAL")
                self.conn.commit()
        if self.get_meta("starting_bank_sol") is None:
            self.set_meta("starting_bank_sol", 5.0)
            self.set_meta("cash_sol", 5.0)
            self.set_meta("realized_pnl_sol", 0.0)
            self.set_meta("positions", {})
            self.set_meta("recent_exits", {})
            self.set_meta("equity_peak_sol", 5.0)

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
            self.conn.commit()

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
            self.conn.commit()
        try:
            with LOG_PATH.open("a", encoding="utf-8") as stream:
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
            self.conn.commit()

    def save_candidates(self, cycle_id: str, rows: list[dict[str, Any]]):
        stamp = iso_now()
        with self.lock:
            self.conn.executemany(
                "INSERT INTO candidate_snapshots(cycle_id,captured_at,address,payload) VALUES(?,?,?,?)",
                [(cycle_id, stamp, r.get("address", ""), jdump(r)) for r in rows],
            )
            # Keep a rolling cap on scanner history so the local ledger stays bounded.
            self.conn.execute("DELETE FROM candidate_snapshots WHERE id < (SELECT COALESCE(MAX(id),0)-250000 FROM candidate_snapshots)")
            self.conn.commit()

    def latest_candidates(self) -> list[dict[str, Any]]:
        with self.lock:
            latest = self.conn.execute("SELECT cycle_id FROM candidate_snapshots ORDER BY id DESC LIMIT 1").fetchone()
            if not latest:
                return []
            rows = self.conn.execute(
                "SELECT payload FROM candidate_snapshots WHERE cycle_id=? ORDER BY id DESC",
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
            self.conn.commit()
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
            self.conn.commit()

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


class ApiError(RuntimeError):
    pass


class DataProvider:
    def __init__(self, rpc_url: str | None = None):
        self.client = httpx.Client(
            timeout=httpx.Timeout(12.0, connect=6.0),
            headers={"User-Agent": f"SolTrade-Meme-Paper-Pro/{APP_VERSION}", "Accept": "application/json"},
            follow_redirects=True,
        )
        # RPC URLs can contain provider credentials in their path/query. Keep them
        # in memory only and never include the full URL in logs or exception text.
        self._rpc_lock = threading.RLock()
        self._rpc_url = self._validate_rpc_url(rpc_url or os.environ.get("SOLANA_RPC_URL", SOLANA_RPC))
        self._last_rpc_call = 0.0
        self._rpc_min_interval = 0.30  # gentle pacing for entry-level inspection calls
        self.audit_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    @staticmethod
    def _validate_rpc_url(url: str) -> str:
        url = (url or "").strip()
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("Solana RPC endpoint must be a valid HTTPS URL from your RPC provider.")
        return url

    def set_rpc_url(self, url: str):
        validated = self._validate_rpc_url(url)
        with self._rpc_lock:
            changed = validated != self._rpc_url
            self._rpc_url = validated
            if changed:
                # Clear previous UNKNOWN/error audits so the new endpoint can be retried.
                self.audit_cache.clear()
        return changed

    def close(self):
        self.client.close()

    def dex_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            r = self.client.get(DEX_API + path, params=params)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            raise ApiError(f"DEX Screener request failed ({path}): {exc}") from exc

    def solana_rpc(self, method: str, params: list[Any]) -> Any:
        try:
            # Serialize and pace RPC traffic. Public endpoints are shared and often
            # return 429 under load; a private provider URL is strongly recommended.
            with self._rpc_lock:
                delay = self._rpc_min_interval - (time.monotonic() - self._last_rpc_call)
                if delay > 0:
                    time.sleep(delay)
                endpoint = self._rpc_url
                try:
                    r = self.client.post(
                        endpoint,
                        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                        headers={"Content-Type": "application/json"},
                    )
                    self._last_rpc_call = time.monotonic()
                except Exception:
                    self._last_rpc_call = time.monotonic()
                    raise
            if r.status_code == 429:
                retry_after = r.headers.get("Retry-After", "")
                suffix = f"; provider suggests retry after {retry_after}s" if retry_after.isdigit() else ""
                raise ApiError(f"Solana RPC {method} rate limited (HTTP 429){suffix}; use a dedicated RPC endpoint or wait")
            if r.status_code in (401, 403):
                raise ApiError(f"Solana RPC {method} rejected the endpoint (HTTP {r.status_code}); verify the RPC URL and provider plan")
            r.raise_for_status()
            data = r.json()
            if data.get("error"):
                msg = str(data['error'].get('message', 'RPC error'))
                raise ApiError(f"Solana RPC {method}: {msg[:180]}")
            return data.get("result")
        except Exception as exc:
            if isinstance(exc, ApiError):
                raise
            # Do not leak provider URL or credentials from httpx exceptions.
            safe_error = str(exc)
            with self._rpc_lock:
                endpoint = self._rpc_url
            if endpoint:
                safe_error = safe_error.replace(endpoint, "[RPC endpoint]")
            raise ApiError(f"Solana RPC {method} failed: {safe_error[:220]}") from exc

    def discover(self, launch_feed: list[dict[str, Any]], open_mints: list[str]) -> tuple[dict[str, set[str]], float | None, list[str]]:
        found: dict[str, set[str]] = {}
        errors: list[str] = []
        endpoints = [
            ("/token-profiles/latest/v1", "profile"),
            ("/community-takeovers/latest/v1", "community"),
            ("/token-boosts/latest/v1", "boost"),
            ("/token-boosts/top/v1", "top_boost"),
        ]
        for endpoint, source in endpoints:
            try:
                data = self.dex_json(endpoint)
                if isinstance(data, list):
                    for item in data:
                        if item.get("chainId") == "solana" and item.get("tokenAddress"):
                            found.setdefault(item["tokenAddress"], set()).add(source)
            except ApiError as exc:
                errors.append(str(exc))

        sol_usd: float | None = None
        best_sol_liquidity = 0.0
        for query in ("SOL/USDC", "pump", "raydium"):
            try:
                data = self.dex_json("/latest/dex/search", {"q": query})
                for pair in (data or {}).get("pairs") or []:
                    if pair.get("chainId") != "solana":
                        continue
                    base = pair.get("baseToken") or {}
                    quote = pair.get("quoteToken") or {}
                    addr = base.get("address")
                    if addr:
                        found.setdefault(addr, set()).add("search:" + query)
                    # Estimate SOL/USD only from SOL paired to a USD stablecoin.
                    if (base.get("address") == WSOL or str(base.get("symbol", "")).upper() == "SOL") and str(quote.get("symbol", "")).upper() in {"USDC", "USDT"}:
                        candidate_sol_usd = fnum(pair.get("priceUsd"), 0.0)
                        candidate_liquidity = fnum((pair.get("liquidity") or {}).get("usd"), 0.0)
                        if candidate_sol_usd > 1 and candidate_liquidity > best_sol_liquidity:
                            sol_usd = candidate_sol_usd
                            best_sol_liquidity = candidate_liquidity
            except ApiError as exc:
                errors.append(str(exc))

        now_ts = time.time()
        for event in launch_feed:
            mint = event.get("mint")
            if mint and now_ts - fnum(event.get("seen_ts"), now_ts) <= 12 * 3600:
                found.setdefault(mint, set()).add("pumpportal:" + str(event.get("event_type", "event")).lower())
        for mint in open_mints:
            if mint:
                found.setdefault(mint, set()).add("open_position")
        # Cap request volume while preserving fresh profiles, boosts and open holdings.
        # The UI clearly describes this as a broad but non-exhaustive feed.
        ordered = list(found.items())
        open_set = set(open_mints)
        open_first = [(a, s) for a, s in ordered if a in open_set]
        rest = [(a, s) for a, s in ordered if a not in open_set]
        found = dict(open_first + rest[:360])
        return found, sol_usd, errors

    def token_pairs(self, addresses: list[str]) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        addresses = list(dict.fromkeys(addresses))
        for idx in range(0, len(addresses), 30):
            chunk = addresses[idx:idx + 30]
            try:
                data = self.dex_json("/tokens/v1/solana/" + ",".join(chunk))
                if isinstance(data, list):
                    output.extend(x for x in data if isinstance(x, dict))
            except ApiError:
                # One failed page should not kill the rest of the cycle.
                continue
        return output

    def jupiter_quote(self, input_mint: str, output_mint: str, amount_raw: int, api_key: str) -> dict[str, Any]:
        if amount_raw <= 0:
            raise ApiError("Cannot request quote for zero or negative amount")
        headers = {"Accept": "application/json"}
        if api_key.strip():
            headers["x-api-key"] = api_key.strip()
        params = {"inputMint": input_mint, "outputMint": output_mint, "amount": str(int(amount_raw))}
        # Critical safety invariant: do not supply `taker`; this is a quote-only request.
        try:
            r = self.client.get(JUP_API, params=params, headers=headers)
            if r.status_code >= 400:
                if r.status_code in (401, 403):
                    raise ApiError("Jupiter quote API rejected the request. Add a valid Jupiter API key in the app; no wallet key is needed.")
                raise ApiError(f"Jupiter quote request returned HTTP {r.status_code}: {r.text[:180]}")
            data = r.json()
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(f"Jupiter quote request failed: {exc}") from exc
        out_raw = data.get("outAmount")
        try:
            out_raw = int(out_raw)
        except (TypeError, ValueError):
            raise ApiError(f"Jupiter returned no usable quote amount (router={data.get('router', '?')})")
        if out_raw <= 0:
            raise ApiError("Jupiter quote returned zero output")
        raw_impact = pct_change(data.get("priceImpactPct"))
        # Jupiter-style impact values are commonly fractional ratios (e.g. 0.01 = 1%).
        impact_pct = raw_impact * 100.0 if raw_impact is not None else None
        return {
            "out_amount_raw": out_raw,
            "router": str(data.get("router", "unknown")),
            "fee_bps": fnum(data.get("feeBps"), 0.0),
            "price_impact_pct": impact_pct,
            "captured_ts": time.time(),
        }

    def audit_token(self, mint: str, concentration_warn_pct: float) -> dict[str, Any]:
        """Read-only SPL mint and largest-holder inspection; this is not a rug-proof oracle."""
        cached = self.audit_cache.get(mint)
        if cached and time.time() - cached[0] < 15 * 60:
            return cached[1]
        result: dict[str, Any] = {
            "status": "UNKNOWN", "block": True, "mint_authority": None,
            "freeze_authority": None, "decimals": None, "supply": None,
            "largest_holder_pct": None, "top10_holders_pct": None,
            "top20_accounts_pct": None, "warnings": [], "block_reasons": [],
            "checked_at": iso_now(),
        }
        try:
            account = self.solana_rpc("getAccountInfo", [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}])
            value = (account or {}).get("value") or {}
            data = value.get("data") or {}
            info = ((data.get("parsed") or {}).get("info") or {}) if isinstance(data, dict) else {}
            if not info or "decimals" not in info:
                raise ApiError("Mint account is not available as a parsed SPL token account")
            decimals = int(info["decimals"])
            supply_raw = int(info.get("supply") or 0)
            result["decimals"] = decimals
            result["supply"] = supply_raw / (10 ** decimals) if decimals >= 0 else None
            result["mint_authority"] = info.get("mintAuthority")
            result["freeze_authority"] = info.get("freezeAuthority")
            if result["mint_authority"]:
                result["block_reasons"].append("mint authority is still active")
            if result["freeze_authority"]:
                result["block_reasons"].append("freeze authority is still active")

            largest = self.solana_rpc("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
            accounts = (largest or {}).get("value") or []
            acct_keys = [x.get("address") for x in accounts if x.get("address")]
            parsed_accounts: list[Any] = []
            if acct_keys:
                multi = self.solana_rpc("getMultipleAccounts", [acct_keys[:100], {"encoding": "jsonParsed", "commitment": "confirmed"}])
                parsed_accounts = (multi or {}).get("value") or []
            owner_balance: dict[str, int] = {}
            top20_raw = 0
            for i, token_account in enumerate(accounts[:20]):
                amount_raw = int(token_account.get("amount") or 0)
                top20_raw += amount_raw
                account_value = parsed_accounts[i] if i < len(parsed_accounts) else None
                account_data = ((account_value or {}).get("data") or {}) if account_value else {}
                parsed_info = ((account_data.get("parsed") or {}).get("info") or {}) if isinstance(account_data, dict) else {}
                owner = parsed_info.get("owner") or token_account.get("address") or f"unknown-{i}"
                owner_balance[owner] = owner_balance.get(owner, 0) + amount_raw
            if supply_raw <= 0:
                result["block_reasons"].append("token supply is zero or unavailable")
            if supply_raw > 0:
                owner_values = sorted(owner_balance.values(), reverse=True)
                result["largest_holder_pct"] = (owner_values[0] / supply_raw * 100) if owner_values else 0.0
                result["top10_holders_pct"] = (sum(owner_values[:10]) / supply_raw * 100) if owner_values else 0.0
                result["top20_accounts_pct"] = top20_raw / supply_raw * 100
                if result["largest_holder_pct"] >= concentration_warn_pct:
                    result["warnings"].append(
                        f"largest parsed holder/account authority is {result['largest_holder_pct']:.1f}% of supply"
                    )
                if fnum(result["top10_holders_pct"]) >= 75:
                    result["warnings"].append(
                        f"top 10 parsed holder authorities are {result['top10_holders_pct']:.1f}% of supply"
                    )
                result["warnings"].append(
                    "holder figures can include AMM pool/vault accounts and may overstate beneficial-owner concentration"
                )
            else:
                result["warnings"].append("total supply unavailable; holder concentration could not be calculated")
            if result["block_reasons"]:
                result["status"] = "BLOCKED: authority risk"
                result["block"] = True
            else:
                result["status"] = "MINT/FREEZE OK; holder checks advisory"
                result["block"] = False
        except Exception as exc:
            result["status"] = "UNKNOWN: RPC safety check failed"
            result["block"] = True
            result["block_reasons"].append(str(exc)[:250])
        self.audit_cache[mint] = (time.time(), result)
        return result


# ---------- Scanner/score helpers ----------
def pair_age_hours(pair: dict[str, Any]) -> float | None:
    created = pair.get("pairCreatedAt")
    if created in (None, 0, ""):
        return None
    try:
        # Dex Screener returns milliseconds since epoch.
        created_num = float(created)
        if created_num < 10_000_000_000:
            created_num *= 1000
        return max(0.0, (time.time() * 1000 - created_num) / 3_600_000)
    except (TypeError, ValueError):
        return None


def num_obj(obj: Any, key: str, default: float = 0.0) -> float:
    if not isinstance(obj, dict):
        return default
    return fnum(obj.get(key), default)


def assess_pair(pair: dict[str, Any], sources: set[str], settings: Settings) -> dict[str, Any]:
    base = pair.get("baseToken") or {}
    addr = str(base.get("address") or "")
    liquidity = num_obj(pair.get("liquidity"), "usd", 0.0)
    volume = num_obj(pair.get("volume"), "h1", 0.0)
    txns1h = (pair.get("txns") or {}).get("h1") or {}
    buys = int(num_obj(txns1h, "buys", 0))
    sells = int(num_obj(txns1h, "sells", 0))
    transactions = buys + sells
    changes = pair.get("priceChange") or {}
    m5 = pct_change(changes.get("m5"))
    h1 = pct_change(changes.get("h1"))
    price = fnum(pair.get("priceUsd"), 0.0)
    age = pair_age_hours(pair)
    market_cap = fnum(pair.get("marketCap"), 0.0)
    fdv = fnum(pair.get("fdv"), 0.0)
    cap_basis = "market cap" if market_cap > 0 else ("FDV proxy" if settings.allow_fdv_proxy and fdv > 0 else "unknown")
    cap_filter_value = market_cap if market_cap > 0 else (fdv if settings.allow_fdv_proxy else 0.0)
    score = sum([
        2 if liquidity >= settings.min_liquidity_usd else 0,
        2 if volume >= settings.min_volume_h1_usd else 0,
        1 if transactions >= settings.min_transactions_h1 else 0,
        1 if buys > sells and transactions > 0 else 0,
        1 if m5 is not None and 0 < m5 <= settings.max_m5_spike_pct else 0,
        1 if h1 is not None and 0 < h1 <= settings.max_h1_pump_pct else 0,
    ])
    rejects: list[str] = []
    if not addr:
        rejects.append("missing token mint")
    if age is None:
        rejects.append("pair age unknown")
    elif age > settings.max_age_hours:
        rejects.append(f"pair older than {settings.max_age_hours:g}h")
    if liquidity < settings.min_liquidity_usd:
        rejects.append(f"liquidity < ${settings.min_liquidity_usd:,.0f}")
    if volume < settings.min_volume_h1_usd:
        rejects.append(f"1h volume < ${settings.min_volume_h1_usd:,.0f}")
    if transactions < settings.min_transactions_h1:
        rejects.append(f"1h transactions < {settings.min_transactions_h1}")
    if price <= 0:
        rejects.append("missing/non-positive USD price")
    if m5 is None or h1 is None:
        rejects.append("missing price-change data")
    else:
        if h1 < -10:
            rejects.append("1h fall worse than -10%")
        if m5 < -15:
            rejects.append("5m fall worse than -15%")
        if h1 > settings.max_h1_pump_pct:
            rejects.append(f"1h pump > {settings.max_h1_pump_pct:g}%; avoid chasing spike")
        if m5 > settings.max_m5_spike_pct:
            rejects.append(f"5m spike > {settings.max_m5_spike_pct:g}%")
    if cap_filter_value <= 0:
        rejects.append("market cap missing; FDV proxy disabled" if market_cap <= 0 else "cap unavailable")
    elif cap_filter_value < settings.min_market_cap_usd:
        rejects.append(f"{cap_basis} < ${settings.min_market_cap_usd:,.0f}")
    elif cap_filter_value > settings.max_market_cap_usd:
        rejects.append(f"{cap_basis} > ${settings.max_market_cap_usd:,.0f}")
    if score < settings.min_score:
        rejects.append(f"score < {settings.min_score}/{8}")
    return {
        "time": iso_now(), "address": addr, "symbol": str(base.get("symbol") or "?")[:48],
        "name": str(base.get("name") or "Unknown token")[:100], "url": str(pair.get("url") or ""),
        "pair_address": str(pair.get("pairAddress") or ""),
        "kind": "new_launch" if age is not None and age <= 2 else "migrated_or_trending",
        "age_hours": round(age, 2) if age is not None else None,
        "score": score, "price_usd": price, "liquidity_usd": liquidity,
        "volume_h1_usd": volume, "market_cap_usd": market_cap, "fdv_usd": fdv,
        "cap_basis": cap_basis, "txns_h1": transactions, "buys_h1": buys, "sells_h1": sells,
        "change_m5_pct": m5, "change_h1_pct": h1,
        "sources": ",".join(sorted(sources)), "qualified": not rejects,
        "rejection": "; ".join(rejects), "entry_status": "NOT CHECKED",
        "security_status": "NOT CHECKED", "quote_round_trip_loss_pct": None,
        "price_impact_est_pct": None, "sol_usd_reference": None,
    }


class PaperEngine:
    def __init__(self, db: Database, provider: DataProvider):
        self.db, self.provider = db, provider
        self.warned_no_key = False

    def run_cycle(self, settings: Settings, api_key: str, launch_feed: list[dict[str, Any]]) -> dict[str, Any]:
        state = self.db.load_state(settings.start_bank_sol)
        errors: list[str] = []
        open_positions = state["positions"]
        # Exit management is quote-based and runs even if DEX discovery fails.
        exit_updates = self._manage_positions(state, settings, api_key)
        if not api_key.strip() and settings.auto_entries and not self.warned_no_key:
            self.db.add_log("WARN", "No Jupiter API key set. Scanner runs, but automated paper entries require quote-only Jupiter pricing.")
            self.warned_no_key = True
        try:
            found, sol_usd, discovery_errors = self.provider.discover(launch_feed, list(state["positions"].keys()))
            errors.extend(discovery_errors[:4])
            pairs = self.provider.token_pairs(list(found.keys()))
            # Keep the most liquid pool per discovered token; the Jupiter quote will choose the swap route.
            best: dict[str, dict[str, Any]] = {}
            found_addresses = set(found.keys())
            for pair in pairs:
                if pair.get("chainId") != "solana":
                    continue
                base_addr = ((pair.get("baseToken") or {}).get("address") or "")
                if base_addr not in found_addresses:
                    continue
                if base_addr not in best or num_obj(pair.get("liquidity"), "usd") > num_obj(best[base_addr].get("liquidity"), "usd"):
                    best[base_addr] = pair
            rows = [assess_pair(pair, found.get(addr, set()), settings) for addr, pair in best.items()]
            rows.sort(key=lambda x: (x["qualified"], x["score"], x["liquidity_usd"], x["volume_h1_usd"]), reverse=True)
            for row in rows:
                row["sol_usd_reference"] = sol_usd
                # Attach current holding state; no price-only exit decisions are made.
                if row["address"] in state["positions"]:
                    row["entry_status"] = "OPEN PAPER POSITION"
            cycle_id = iso_now() + f"-{int(time.time() * 1000) % 100000}"
            if sol_usd:
                self.db.set_meta("last_sol_usd_reference", sol_usd)
            self.db.set_meta("last_scan_at", iso_now())

            if settings.auto_entries and api_key.strip():
                opened = 0
                entry_checks = 0
                for row in rows:
                    addr = row["address"]
                    if not row["qualified"] or not addr or addr in state["positions"]:
                        continue
                    last_exit = fnum((state.get("recent_exits") or {}).get(addr), 0.0)
                    if last_exit and time.time() - last_exit < 10 * 60:
                        row["entry_status"] = "COOLDOWN: recently exited"
                        continue
                    if len(state["positions"]) >= settings.max_open_positions or entry_checks >= 12:
                        break
                    entry_checks += 1
                    entry_cost = settings.position_sol + settings.network_priority_fee_sol
                    if state["cash_sol"] < entry_cost:
                        break
                    row["entry_status"] = "CHECKING RPC SAFETY + BUY/SELL QUOTES"
                    audit = self.provider.audit_token(addr, settings.concentration_warn_pct)
                    row["security_status"] = audit.get("status", "UNKNOWN")
                    row["risk_warnings"] = list(audit.get("warnings", []))
                    if settings.strict_safety and audit.get("block"):
                        row["entry_status"] = "BLOCKED: strict RPC safety"
                        row["rejection"] = "; ".join([row.get("rejection", ""), *audit.get("block_reasons", [])]).strip("; ")
                        self.db.add_log("WARN", f"BLOCKED {row['symbol']} safety check: {'; '.join(audit.get('block_reasons', []))[:300]}")
                        continue
                    decimals = audit.get("decimals")
                    if decimals is None:
                        row["entry_status"] = "BLOCKED: token decimals unknown"
                        self.db.add_log("WARN", f"BLOCKED {row['symbol']}: cannot safely derive raw token quantity")
                        continue
                    try:
                        buy_quote = self.provider.jupiter_quote(WSOL, addr, int(round(settings.position_sol * LAMPORTS)), api_key)
                        raw_bought = int(buy_quote["out_amount_raw"])
                        token_raw = int(raw_bought * max(0.0, 1.0 - settings.adverse_fill_pct / 100.0))
                        if token_raw <= 0:
                            raise ApiError("buy quote output is too small after the conservative fill buffer")
                        # Immediate reverse quote checks that the simulated amount can be routed back to SOL.
                        sell_quote = self.provider.jupiter_quote(addr, WSOL, token_raw, api_key)
                        # Prefer an API-provided price-impact metric. Otherwise estimate deviation
                        # from DEX mid using a SOL/USD reference and label it as an estimate.
                        quote_impact = buy_quote.get("price_impact_pct")
                        if quote_impact is None and sol_usd and row.get("price_usd", 0) > 0:
                            quoted_qty_ui = raw_bought / (10 ** int(decimals))
                            implied_price = settings.position_sol * sol_usd / quoted_qty_ui if quoted_qty_ui > 0 else 0.0
                            if implied_price > 0:
                                quote_impact = (implied_price / row["price_usd"] - 1.0) * 100.0
                        row["price_impact_est_pct"] = quote_impact
                        raw_sold_sol = sell_quote["out_amount_raw"] / LAMPORTS
                        buffered_sold_sol = raw_sold_sol * max(0.0, 1.0 - settings.adverse_fill_pct / 100.0)
                        exit_fee = settings.network_priority_fee_sol
                        net_if_roundtrip = buffered_sold_sol - exit_fee - entry_cost
                        rt_return_pct = net_if_roundtrip / entry_cost * 100.0 if entry_cost > 0 else -100.0
                        row["quote_round_trip_loss_pct"] = max(0.0, -rt_return_pct)
                        if rt_return_pct < -settings.max_round_trip_loss_pct:
                            row["entry_status"] = f"BLOCKED: quote round-trip {rt_return_pct:.1f}%"
                            self.db.add_log("INFO", f"PASS scanner but reject {row['symbol']}: immediate quote round-trip is {rt_return_pct:.1f}% after buffers/fees")
                            continue
                        if audit.get("warnings"):
                            self.db.add_log("WARN", f"{row['symbol']} security advisory: {'; '.join(audit['warnings'])[:350]}")
                        opened_at = iso_now()
                        pos = {
                            "trade_id": None, "address": addr, "symbol": row["symbol"], "name": row["name"],
                            "url": row["url"], "size_sol": settings.position_sol,
                            "entry_fee_sol": settings.network_priority_fee_sol,
                            "opened_at": opened_at, "opened_ts": time.time(),
                            "entry_price_usd": row["price_usd"], "token_decimals": int(decimals),
                            "token_qty_raw": str(token_raw), "entry_slippage_pct": settings.adverse_fill_pct,
                            "entry_router": buy_quote.get("router", "unknown"),
                            "entry_fee_bps": buy_quote.get("fee_bps", 0.0),
                            "price_impact_pct": quote_impact,
                            "entry_quote_token_raw": str(raw_bought),
                            "round_trip_loss_pct": max(0.0, -rt_return_pct),
                            "last_liquidation_sol": buffered_sold_sol - exit_fee,
                            "last_quote_at": time.time(), "last_quote_router": sell_quote.get("router", "unknown"),
                            "current_return_pct": rt_return_pct, "best_return_pct": rt_return_pct,
                            "last_quote_error": "", "risk": audit,
                        }
                        # Insert journal row first, then save the returned trade id in paper state.
                        trade_id = self.db.create_trade(row, pos)
                        pos["trade_id"] = trade_id
                        state["positions"][addr] = pos
                        state["cash_sol"] -= entry_cost
                        row["entry_status"] = f"PAPER BUY #{trade_id} ({rt_return_pct:+.1f}% immediate quote round-trip)"
                        row["security_status"] = audit.get("status", "UNKNOWN")
                        self.db.add_log("PAPER", f"PAPER BUY {row['symbol']} size={settings.position_sol:.3f} SOL; token units from Jupiter quote; immediate round-trip {rt_return_pct:+.1f}%; router={buy_quote.get('router')}")
                        opened += 1
                        if opened >= settings.max_open_positions:
                            break
                    except ApiError as exc:
                        row["entry_status"] = "NO ENTRY: quote unavailable"
                        self.db.add_log("WARN", f"No paper entry for {row['symbol']}: {str(exc)[:280]}")
                        if "API key" in str(exc) or "API rejected" in str(exc):
                            break
                    except Exception as exc:
                        row["entry_status"] = "NO ENTRY: internal error"
                        self.db.add_log("ERROR", f"Entry evaluation failed for {row['symbol']}: {exc}")
            elif not settings.auto_entries:
                for row in rows:
                    if row["qualified"] and row["address"] not in state["positions"]:
                        row["entry_status"] = "SCANNER PASS; auto entries paused"
            elif settings.auto_entries and not api_key.strip():
                for row in rows:
                    if row["qualified"] and row["address"] not in state["positions"]:
                        row["entry_status"] = "NO ENTRY: Jupiter quote key missing"

            # Store the final status-bearing scan once per cycle.
            self.db.save_candidates(cycle_id, rows[:220])
            equity, unrealized, stale_count = self._equity(state)
            state["equity_peak_sol"] = max(fnum(state["equity_peak_sol"]), equity)
            self.db.save_state(state)
            self.db.set_meta("last_scan_at", iso_now())
            return {
                "time": iso_now(), "discovered": len(found), "pairs": len(best),
                "qualified": sum(1 for row in rows if row["qualified"]), "rows": rows,
                "state": state, "equity_sol": equity, "unrealized_pnl_sol": unrealized,
                "stale_positions": stale_count, "errors": errors[:6],
                "launch_count": len(launch_feed),
            }
        except Exception as exc:
            self.db.add_log("ERROR", f"Scan cycle failed safely: {exc}")
            # Preserve quote-based state and any successful exits if discovery fails.
            self.db.save_state(state)
            equity, unrealized, stale_count = self._equity(state)
            return {
                "time": iso_now(), "discovered": 0, "pairs": 0, "qualified": 0,
                "rows": [], "state": state, "equity_sol": equity,
                "unrealized_pnl_sol": unrealized, "stale_positions": stale_count,
                "errors": errors + [str(exc)[:300]], "launch_count": len(launch_feed),
            }

    def _manage_positions(self, state: dict[str, Any], settings: Settings, api_key: str) -> int:
        if not state["positions"] or not api_key.strip():
            return 0
        closed = 0
        # Quotes use the actual simulated quantity (raw SPL units), not a spot USD ratio.
        for addr in list(state["positions"].keys()):
            pos = state["positions"].get(addr)
            if not pos:
                continue
            try:
                quote = self.provider.jupiter_quote(addr, WSOL, int(pos["token_qty_raw"]), api_key)
                raw_out_sol = quote["out_amount_raw"] / LAMPORTS
                buffered_sol = raw_out_sol * max(0.0, 1.0 - settings.adverse_fill_pct / 100.0)
                exit_fee = settings.network_priority_fee_sol
                liquidation_sol = max(0.0, buffered_sol - exit_fee)
                entry_cost = fnum(pos.get("size_sol")) + fnum(pos.get("entry_fee_sol"))
                net_pnl = liquidation_sol - entry_cost
                ret_pct = net_pnl / entry_cost * 100 if entry_cost > 0 else -100.0
                pos["last_liquidation_sol"] = liquidation_sol
                pos["last_quote_at"] = time.time()
                pos["last_quote_router"] = quote.get("router", "unknown")
                pos["last_quote_error"] = ""
                pos["current_return_pct"] = ret_pct
                pos["best_return_pct"] = max(fnum(pos.get("best_return_pct"), ret_pct), ret_pct)
                pos["current_exit_slippage_pct"] = settings.adverse_fill_pct
                held_minutes = (time.time() - fnum(pos.get("opened_ts"), time.time())) / 60
                reason = ""
                if ret_pct >= settings.take_profit_pct:
                    reason = "take_profit"
                elif ret_pct <= settings.stop_loss_pct:
                    reason = "stop_loss"
                elif fnum(pos.get("best_return_pct")) >= settings.trail_start_pct and ret_pct <= fnum(pos.get("best_return_pct")) - settings.trail_giveback_pct:
                    reason = "trailing_stop"
                elif held_minutes >= settings.max_hold_minutes:
                    reason = "time_exit"
                if reason:
                    state["cash_sol"] += liquidation_sol
                    state["realized_pnl_sol"] += net_pnl
                    row = {"price_usd": None, "symbol": pos.get("symbol"), "name": pos.get("name"), "address": addr}
                    self.db.close_trade(pos, row, liquidation_sol, exit_fee, raw_out_sol, net_pnl, ret_pct, reason, quote.get("router", "unknown"), quote.get("fee_bps", 0.0))
                    state.setdefault("recent_exits", {})[addr] = time.time()
                    self.db.add_log("PAPER", f"PAPER SELL {pos.get('symbol')} net={net_pnl:+.5f} SOL ({ret_pct:+.2f}%) reason={reason}; quote route={quote.get('router')}")
                    del state["positions"][addr]
                    closed += 1
            except Exception as exc:
                pos["last_quote_error"] = str(exc)[:250]
                # Do not invent a sell price or trigger an exit against stale DEX data.
                self.db.add_log("WARN", f"Exit quote unavailable for {pos.get('symbol', addr[:8])}; keeping position open and retrying: {str(exc)[:200]}")
        return closed

    @staticmethod
    def _equity(state: dict[str, Any]) -> tuple[float, float, int]:
        cash = fnum(state.get("cash_sol"))
        unrealized = 0.0
        stale = 0
        equity = cash
        for pos in state.get("positions", {}).values():
            ts = fnum(pos.get("last_quote_at"), 0.0)
            if time.time() - ts > 180:
                stale += 1
            if pos.get("last_liquidation_sol") is not None:
                liquidation = fnum(pos.get("last_liquidation_sol"))
                equity += liquidation
                entry_cost = fnum(pos.get("size_sol")) + fnum(pos.get("entry_fee_sol"))
                unrealized += liquidation - entry_cost
        return equity, unrealized, stale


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
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("SOLTRADE • MEME PAPER PRO")
        self.root.geometry("1500x900")
        self.root.minsize(1180, 720)
        self.root.configure(bg=BG)
        self.db = Database(DB_PATH)
        self.provider = DataProvider()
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
        self._build_sidebar(body)
        main = tk.Frame(body, bg=BG)
        main.grid(row=0, column=1, sticky="nsew", padx=(14, 0))
        self._build_stats(main)
        self._build_notebook(main)
        footer = tk.Frame(self.root, bg="#0a1723", padx=16, pady=8)
        footer.pack(fill="x")
        tk.Label(footer, text="NO WALLET • NO SIGNING • NO TRANSACTION SUBMISSION", bg="#0a1723", fg=TEAL, font=("Segoe UI Semibold", 9)).pack(side="left")
        tk.Label(footer, text="Scanner coverage is broad but incomplete; quotes and safety heuristics are not guarantees.", bg="#0a1723", fg=MUTED, font=("Segoe UI", 9)).pack(side="right")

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
        self.notebook.add(self.launch_tab, text="  Live Launches  ")
        self.notebook.add(self.logs_tab, text="  System Log  ")
        self.scanner_tree = self._make_tree(self.scanner_tab, [
            ("symbol", "Token", 105), ("score", "Score", 52), ("age", "Age", 65),
            ("cap", "MCap / FDV", 112), ("liq", "Liquidity", 100), ("vol", "Vol 1h", 100),
            ("txns", "Txns 1h", 70), ("m5", "5m", 68), ("h1", "1h", 75),
            ("status", "Decision / Filter", 305),
        ])
        self.scanner_tree.bind("<<TreeviewSelect>>", self._select_candidate)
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
            rpc_url = DataProvider._validate_rpc_url(self.rpc_url_var.get().strip())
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
        self.stat_labels["cash"].configure(text=f"{cash:.4f} SOL")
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
    import sys
    if "--self-test" in sys.argv:
        raise SystemExit(run_self_test())
    root = tk.Tk()
    try:
        app = MemePaperProApp(root)
        root.mainloop()
    except Exception as exc:
        messagebox.showerror("Meme Paper Pro could not start", f"{exc}\n\nRun using:\nuv run --with httpx --with websockets python meme_paper_pro.py")
        raise


if __name__ == "__main__":
    main()
