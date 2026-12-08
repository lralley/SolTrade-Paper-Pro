# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to assist with this refactor of the v1.1 code.
"""Pair qualification and ranking inputs."""
from __future__ import annotations

import time
from typing import Any
from soltrade.common import Settings, fnum, iso_now, pct_change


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
