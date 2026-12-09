# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to assist with this refactor of the v1.1 code.
"""Paper-trade execution, position management and portfolio valuation."""
from __future__ import annotations

import time
from uuid import uuid4
from typing import Any
from soltrade.common import LAMPORTS, Settings, WSOL, fnum, iso_now
from soltrade.storage import Database
from soltrade.provider import ApiError, MarketDataProvider
from soltrade.strategy import assess_pair, num_obj


class PaperEngine:
    def __init__(self, db: Database, provider: MarketDataProvider, *, quotes_require_key: bool = True):
        self.db, self.provider = db, provider
        self.quotes_require_key = quotes_require_key
        self.warned_no_key = False

    def _quotes_available(self, api_key: str) -> bool:
        return not self.quotes_require_key or bool(api_key.strip())

    def run_cycle(self, settings: Settings, api_key: str, launch_feed: list[dict[str, Any]]) -> dict[str, Any]:
        state = self.db.load_state(settings.start_bank_sol)
        errors: list[str] = []
        open_positions = state["positions"]
        # Exit management is quote-based and runs even if DEX discovery fails.
        exit_updates = self._manage_positions(state, settings, api_key)
        if not self._quotes_available(api_key) and settings.auto_entries and not self.warned_no_key:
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
            cycle_id = uuid4().hex
            if sol_usd:
                self.db.set_meta("last_sol_usd_reference", sol_usd)
            self.db.set_meta("last_scan_at", iso_now())

            if settings.auto_entries and self._quotes_available(api_key):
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
                        self.db.add_log("PAPER", f"PAPER BUY {row['symbol']} size={settings.position_sol:.3f} SOL; token units from provider quote; immediate round-trip {rt_return_pct:+.1f}%; router={buy_quote.get('router')}")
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
            elif settings.auto_entries and not self._quotes_available(api_key):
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
        if not state["positions"] or not self._quotes_available(api_key):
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
