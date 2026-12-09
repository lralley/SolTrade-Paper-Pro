# I acknowledge the use of OpenAI ChatGPT (https://chatgpt.com/) to generate this command-line interface.
"""Run a bundled paper-trading replay using Python's standard library."""
import argparse
import sqlite3
from pathlib import Path

from soltrade.common import Settings
from soltrade.provider import ApiError
from soltrade.replay import advance
from soltrade.storage import Database


def candidates(rows):
    if not rows:
        print("No candidates yet. Advance the replay with step.")
    for row in rows:
        reason = row["rejection"] or row["entry_status"]
        print(f"{row['symbol']}  score {row['score']}/8  {reason}")


def portfolio(db):
    state = db.load_state(Settings().start_bank_sol)
    print(f"Cash {state['cash_sol']:.6f} SOL | Realised P&L {state['realized_pnl_sol']:+.6f} SOL")
    print(f"Open positions: {len(state['positions'])}")
    for pos in state["positions"].values():
        print(f"  {pos['symbol']}  size {pos['size_sol']:.6f} SOL")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["step", "scan", "portfolio", "history"])
    parser.add_argument("--db", type=Path, default=Path("offline-replay.db"),
                        help="Path to a dedicated replay ledger (default: offline-replay.db)")
    args = parser.parse_args(argv)
    try:
        if args.db.exists() and args.db.stat().st_size:
            source = sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                tag = source.execute("SELECT value FROM meta WHERE key='replay_format'").fetchone()
                if tag != ("1",):
                    raise ValueError("Choose a dedicated replay database or a new file.")
            finally:
                source.close()
        db = Database(args.db)
        try:
            db.set_meta("replay_format", 1)
            if args.command == "step":
                result = advance(db)
                if result is None:
                    print("Replay complete. Use history to inspect the ledger.")
                else:
                    print(result[0])
                    candidates(result[1]["rows"])
                    portfolio(db)
            elif args.command == "scan":
                candidates(db.latest_candidates())
            elif args.command == "portfolio":
                portfolio(db)
            else:
                trades = db.list_trades()
                if not trades:
                    print("No paper trades yet.")
                for t in trades:
                    print(f"#{t['id']} {t['symbol']} {t['status']} {t['exit_reason'] or ''}")
        finally:
            db.close()
    except (OSError, ValueError, sqlite3.Error, ApiError) as exc:
        parser.exit(1, f"Replay error: {exc}\n")


if __name__ == "__main__":
    main()
