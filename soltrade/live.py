# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to assist with this refactor of the v1.1 code.
"""Read-only live market data, token audits and quote access."""
from __future__ import annotations

import os
import threading
import time
from typing import Any
from urllib.parse import urlparse
import httpx
from soltrade.common import APP_VERSION, DEX_API, JUP_API, SOLANA_RPC, WSOL, fnum, iso_now, pct_change

from soltrade.provider import ApiError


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
