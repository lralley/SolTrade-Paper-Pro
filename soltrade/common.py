# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to assist with this refactor of the v1.1 code.
"""Settings, shared values and conversion functions."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


APP_VERSION = "1.1.0"
DEX_API = "https://api.dexscreener.com"
JUP_API = "https://api.jup.ag/swap/v2/order"
SOLANA_RPC = "https://api.mainnet-beta.solana.com"
WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
LAMPORTS = 1_000_000_000
POLL_SECONDS = 60
ROOT = Path(__file__).resolve().parent.parent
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
