# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to generate this replay provider.
"""Offline synthetic market and resumable replay session."""
import json
import time
from pathlib import Path

from soltrade.common import LAMPORTS, WSOL, Settings
from soltrade.engine import PaperEngine
from soltrade.provider import ApiError

FIXTURE = Path(__file__).with_name("fixtures") / "session.json"


class ReplayMarket:
    """Synthetic tokens have six decimals. Quotes use integer lamport prices."""

    def __init__(self, scenario, frame):
        self.scenario = scenario
        self.price = frame["lamportsPerToken"]
        self.tokens = {p["baseToken"]["address"]: p for p in scenario["pairs"]}

    def discover(self, launch_feed, open_mints):
        return {mint: {"replay"} for mint in self.tokens}, self.scenario["solUsd"], []

    def token_pairs(self, addresses):
        pairs = []
        for mint in addresses:
            pair = self.tokens[mint].copy()
            pair["pairCreatedAt"] = int((time.time() - pair["ageHours"] * 3600) * 1000)
            pair["priceUsd"] = self.price * self.scenario["solUsd"] / LAMPORTS
            pairs.append(pair)
        return pairs

    def audit_token(self, mint, concentration_warn_pct):
        if mint not in self.tokens:
            raise ApiError("Unknown fixture mint")
        return {"status": "FIXTURE PASS", "decimals": 6, "warnings": [], "block": False}

    def jupiter_quote(self, input_mint, output_mint, amount_raw, api_key):
        if input_mint == WSOL and output_mint in self.tokens:
            amount = amount_raw * 1_000_000 // self.price
        elif output_mint == WSOL and input_mint in self.tokens:
            amount = amount_raw * self.price // 1_000_000
        else:
            raise ApiError("No fixture route for this pair")
        return {"out_amount_raw": amount, "router": "offline replay", "price_impact_pct": 0.0}


def advance(db):
    """Play exactly one frame, even when two clients request a step together."""
    scenario = json.loads(FIXTURE.read_text(encoding="utf-8"))
    with db.transaction():
        index = db.get_meta("replay_frame", 0)
        if index >= len(scenario["frames"]):
            return None
        frame = scenario["frames"][index]
        engine = PaperEngine(db, ReplayMarket(scenario, frame), quotes_require_key=False)
        result = engine.run_cycle(Settings(), "", [])
        if result["errors"]:
            raise ApiError("; ".join(result["errors"]))
        db.set_meta("replay_frame", index + 1)
    return frame["label"], result
