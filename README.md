# SolTrade Paper Pro

SolTrade Paper Pro is a Python bot that discovers active Solana tokens, scores candidates and automatically opens and closes simulated positions using live quotes. The Tkinter dashboard monitors the market while it is running. All funds are virtual and the trade ledger is stored locally in SQLite. The application does not connect to a wallet, sign transactions or submit trades.

## Open the project on Windows

Install [Python 3.10 or later](https://www.python.org/downloads/) with Tkinter and SQLite. [Download the repository ZIP](https://github.com/lralley/SolTrade-Paper-Pro/archive/refs/heads/main.zip), extract it, and open the inner folder containing `meme_paper_pro.py`, `soltrade` and `tests`. Click the File Explorer address bar, type `cmd` and press Enter. Run all commands below in this folder. If Windows uses the Python launcher, substitute `py` for commands beginning with `python`.

- [Start live paper trading](#start-live-paper-trading) to scan current markets in the GUI.
- [Run the offline assessment demo](#run-the-offline-assessment-demo) to exercise the same trading rules with bundled data in the GUI and CLI.
- [Run the offline tests](#run-the-offline-tests) to check the implementation without provider credentials.

## Start live paper trading

### Get your live credentials

| Provider | How to get the value | Where it goes |
| --- | --- | --- |
| Jupiter | Sign in to the [Jupiter Developer Portal](https://developers.jup.ag/portal), generate an API key and copy it. This bot requires a key to use live quotes for automatic paper entries and exits. | Paste the key in **Jupiter API key (quote-only)**. |
| Helius (optional) | Sign in to the [Helius Dashboard](https://dashboard.helius.dev/), create or select a project and copy its **Mainnet HTTPS RPC endpoint**, including its API key. The app can also use the default public Solana RPC endpoint. | Paste the **full URL** in **Solana RPC endpoint**. The bot uses it to check token authorities and concentration. |

Keep both values private, including the full Helius URL. Exclude them from GitHub, screenshots and the assessment video.

### Launch the dashboard

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run:

```cmd
uv run --with httpx --with websockets python ".\meme_paper_pro.py"
```

On macOS or Linux, use `meme_paper_pro.py` as the script path. The first live launch may download dependencies. Enter the credentials above, enable **Auto paper entries**, keep **Strict RPC safety gate** enabled, click **Apply settings**, then **Start Paper Engine**. Leave the dashboard running to monitor open positions. Check the scanner for scores and rejection reasons. A scan may produce zero trades when the filters, safety checks or quote requirements fail. Closing the application stops monitoring and preserves its ledger.

**Optional one-time setup on Windows.** Search Start for **Edit environment variables for your account**. Under **User variables**, add `JUPITER_API_KEY` with your Jupiter key and, if using Helius, `SOLANA_RPC_URL` with your full HTTPS RPC URL. Close the dashboard and terminal, open a fresh Command Prompt and relaunch. The dashboard loads these values at startup.

## Run the offline assessment demo

Once Python and the source are installed, the offline demo runs with the standard library and bundled market data. You can skip uv, all provider setup and the live launch command.

**Start in the GUI.** Choose a fresh ledger filename for the first run.

```shell
python meme_paper_pro.py --offline --db assessment-demo.db
```

Click **Advance one step** once. In the scanner, DEMO scores 8/8. THIN scores 6/8 but fails the minimum liquidity requirement. Open **Open Positions** to see the 0.5 SOL simulated position. Cash is 4.499950 SOL after the entry and fee. Close the window.

**Resume in the CLI.** Run these commands from the same folder. Using the same ledger filename lets the CLI recover the GUI session.

```shell
python -m soltrade.cli portfolio --db assessment-demo.db
python -m soltrade.cli step --db assessment-demo.db
python -m soltrade.cli history --db assessment-demo.db
```

The first command shows one open position. The next fixture supplies a higher exit quote, triggering take profit. The final balance is 5.140187 SOL with zero open positions. History shows `#1 DEMO CLOSED take_profit`. The replay has two steps. To repeat the demonstration, use a new filename throughout.

## CLI-only session

```shell
python -m soltrade.cli step --db cli-demo.db
python -m soltrade.cli scan --db cli-demo.db
python -m soltrade.cli portfolio --db cli-demo.db
python -m soltrade.cli step --db cli-demo.db
python -m soltrade.cli history --db cli-demo.db
```

Only `step` advances the replay. The other commands display the latest saved candidates, portfolio or trade ledger. Both interfaces use `offline-replay.db` when the replay database path is omitted.

## Design and scope

The shared engine selects the most liquid pool for each discovered token and ranks candidates by qualification, score, liquidity and hourly volume. A high score alone cannot open a position. Entry checks also cover token safety and the cost of immediately reversing a simulated purchase. The engine manages open positions against subsequent quotes and applies fees and adverse-fill assumptions.

| Location | Responsibility |
| --- | --- |
| `meme_paper_pro.py` | Tkinter dashboard, offline step control and original self-test |
| `soltrade/cli.py` | Terminal commands and output |
| `soltrade/strategy.py`, `soltrade/engine.py` | Candidate assessment, simulated execution and portfolio decisions |
| `soltrade/provider.py`, `soltrade/live.py` | Market-data interface and live HTTP adapter |
| `soltrade/replay.py`, `soltrade/fixtures/session.json` | Synthetic quotes, two replay snapshots and session progression |
| `soltrade/storage.py` | SQLite persistence for candidates, positions, balances and trades |

The reproducible CLI and GUI demonstration uses synthetic quotes. Its return illustrates how the program accounts for a trade. It provides no estimate of real-world performance.

## Run the offline tests

```shell
python -m unittest discover -s tests -v
python meme_paper_pro.py --self-test
```

The Windows run for pull request #8 passed all 12 tests in 3.163 seconds, plus the original self-test. The suite covers SQLite recovery, GUI-to-CLI session recovery, liquidity thresholds, malformed quote amounts, and timeout handling. A failed entry preserves cash and history. A failed exit records the error and leaves the position open for a later valid quote. The Tkinter widget test needs a graphical display and reports a skip when one is unavailable.

## Prior work and assessment development

Meme Paper Pro v1.1.0 was a personal project before the assessment. The original Tkinter application already provided discovery, scoring, simulated trading, risk controls and SQLite storage. The assessment work extracted shared modules, added an offline CLI and replay provider, connected the existing GUI to that replay, and added automated tests and quote validation.

- [Original v1.1 source baseline](https://github.com/lralley/SolTrade-Paper-Pro/commit/69d562cda0fbdc79c7d38241da80aade64870a29)
- [Shared-core extraction, PR #2](https://github.com/lralley/SolTrade-Paper-Pro/pull/2)
- [Offline CLI and SQLite recovery, PR #4](https://github.com/lralley/SolTrade-Paper-Pro/pull/4)
- [Dashboard replay, PR #6](https://github.com/lralley/SolTrade-Paper-Pro/pull/6)
- [Quote validation and offline risk tests, PR #8](https://github.com/lralley/SolTrade-Paper-Pro/pull/8)
