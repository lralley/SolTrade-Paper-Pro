# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to assist with this refactor of the v1.1 code.
"""Market data required by the paper engine."""
from __future__ import annotations

from typing import Any, Protocol


class ApiError(RuntimeError):
    """Market data or a quote could not be obtained."""


class MarketDataProvider(Protocol):
    """Discovery, safety and pricing operations used during a scan."""

    def discover(self, launch_feed: list[dict[str, Any]], open_mints: list[str]) -> tuple[dict[str, set[str]], float | None, list[str]]:
        ...

    def token_pairs(self, addresses: list[str]) -> list[dict[str, Any]]:
        ...

    def jupiter_quote(self, input_mint: str, output_mint: str, amount_raw: int, api_key: str) -> dict[str, Any]:
        ...

    def audit_token(self, mint: str, concentration_warn_pct: float) -> dict[str, Any]:
        ...
