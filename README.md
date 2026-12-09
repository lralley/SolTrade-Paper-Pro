# SolTrade Paper Pro

SolTrade Paper Pro simulates a Solana token portfolio in Python. The scanner scores candidates, applies liquidity and risk checks, and records simulated entries and exits in SQLite. All trading uses virtual funds. The application has no wallet connection, signing or transaction submission.

## Run the offline assessment demo

Use Python 3.10 or later with SQLite and Tkinter. Extract the submission ZIP or download and extract the repository, then open a terminal in the folder containing `meme_paper_pro.py`. The offline demo uses the standard library and the bundled market data. It requires no package downloads, credentials or network connection once Python and the source are on the machine. On Windows, substitute `py` for `python` if your installation uses the Python launcher.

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

The reproducible CLI and GUI demonstration uses synthetic quotes. Its return illustrates how the program accounts for a trade. It provides no estimate of real-world performance. The original GUI also offers optional live-data scanning. With internet access and uv installed, launch it using `uv run --with httpx --with websockets python meme_paper_pro.py`. The accompanying v1.1 guide describes optional provider setup.

## Tests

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

## GenAI acknowledgement

OpenAI ChatGPT helped write this README, develop the refactor, replay interfaces and tests, and prepare GitHub issue and pull-request descriptions. The Windows test results and manual GUI-to-CLI demonstration were verified on the student's machine.
