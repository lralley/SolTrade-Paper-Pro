SOLTRADE MEME PAPER PRO — INSTALL AND SAFETY GUIDE
Version 1.1.0

WHAT CHANGED IN V1.1
- Added a configurable, masked Solana HTTPS RPC endpoint field.
- Defaults to the shared public RPC endpoint, which may rate-limit requests.
- Adds modest request pacing and clearer HTTP 429/401/403 messages.
- Masks provider endpoints and redacts them from RPC error logs because URLs may contain credentials.
- Changing the endpoint clears cached token safety checks so they can be retried.
- Still paper-only: no wallet, signing, or transaction submission.

INSTALL / UPDATE ON WINDOWS
1. Stop the paper engine and close the app.
2. Extract this ZIP into the same project folder as your existing meme_paper_pro.py.
3. Allow Windows to replace meme_paper_pro.py when prompted. Keep the same folder so the existing meme_paper_pro.db ledger remains in place.
4. Relaunch using:

   uv run --with httpx --with websockets python meme_paper_pro.py

Do not overwrite main.py, trading.py, config.json, run.cmd, or run.ps1. This companion remains separate from original SolTrade v3.0.0.

CONFIGURING A SOLANA RPC ENDPOINT
The screenshot error `429 Too Many Requests` is from the shared public Solana RPC, not a Jupiter quote error. The public endpoint is rate-limited and not intended for sustained application usage. Use a dedicated HTTPS RPC endpoint from a provider with a free/testing plan. Provider comparison guidance:
https://solana.com/docs/rpc/providers

Example provider pricing / plans (check current terms and usage allowances before use):
https://www.helius.dev/pricing

In the GUI's left Engine Controls panel, scroll to SAFETY / QUOTES. Enter the full HTTPS endpoint URL into “Solana RPC endpoint”. A URL may contain an API key in its path or query string, so treat the whole URL as secret. The field is masked, and the app keeps it in memory only. Do not send the URL or screenshot to anyone. Keep the Jupiter API key in its separate Jupiter field.

Click “Apply settings”, then keep “Strict RPC safety gate” checked. If the endpoint works, the 429 RPC errors should stop and the token checks can continue. 401/403 means the provider URL/auth/plan should be checked. Continued 429s usually mean the provider limit is being reached; wait or review the provider dashboard. Do not disable safety checks to get entries.

JUPITER QUOTE ACCESS
Automatic paper entries/exits require a Jupiter API key for quote-only pricing. This key is separate from the Solana RPC endpoint. The app calls Jupiter's quote/order endpoint without a taker address and does not use transaction signing or submission. Keep both the Jupiter key and RPC URL secret; neither should be shared in screenshots.

SAFETY AND SIMULATION LIMITATIONS
- The scanner discovers DEX pairs and candidate launches; coverage is broad but incomplete.
- The app checks mint/freeze authorities and token-account concentration where its RPC data allows. Unknown RPC checks block entries with Strict RPC safety gate enabled.
- Token-account concentration can be misleading because AMM pools/vaults are token accounts; this is a heuristic, not a safety guarantee.
- An API quote is not a completed transaction, cannot guarantee a future sell route, and does not simulate transaction landing failures, MEV, every transfer restriction, hidden malicious program behavior, or every pool/account risk.
- Network fee and adverse-fill buffers are assumptions, not guaranteed actual execution costs.
- Do not interpret initial paper results as proof of profitability. Strategy performance remains unproven until tested across sufficient independent trades and market regimes; past results cannot guarantee future returns.

FILES
- meme_paper_pro.py — application
- meme_paper_pro.db — local paper positions, trades, candidates, launch events and system log
- meme_paper_pro.log — local text log

SELF-TEST (no network, no wallet):
   uv run --with httpx --with websockets python meme_paper_pro.py --self-test
