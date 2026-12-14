# TailPulse

**End-to-end Solana long-tail workflow: Discover Pools → Audit Token → Scan Wallet → Share Blink/Card.**

Live demo: https://35-252-170-0.sslip.io
Repository: https://github.com/xiaokui798/tailpulse-solana

Long-tail Solana pools move fast and rug faster. TailPulse puts momentum and risk in one workflow: discover pools that are actually moving, audit a token's on-chain permissions and holder concentration, scan your own wallet's SPL holdings for the same risks, and share any verdict as a Blink or PNG card.

![Pool momentum board](docs/screenshots/01-pools.png)
![Token risk audit](docs/screenshots/02-audit.png)
![Wallet risk scan](docs/screenshots/03-wallet.png)

## Features

1. **Pool Momentum Board** — Trending and newly created Solana pools with liquidity, 24h volume, price change, transaction counts, a momentum score, and a wash-risk flag when 24h volume exceeds 15× liquidity (Vol/Liq > 15). Click any pool to audit its base token.
2. **Token Risk Audit** — A transparent 0–100 risk score with grade and a plain-language verdict. Inputs are read live from Solana mainnet: Mint Authority, Freeze Authority, Token-2022 extensions (e.g. permanent delegate, transfer hook, transfer fee, default-frozen), supply, and top-10 holder concentration — combined with market signals (liquidity, Vol/Liq wash-risk). Every penalty in the breakdown is shown with its reason, so the verdict can be audited instead of trusted.
3. **Wallet Risk Scan** — Paste a Solana wallet address (or connect Phantom read-only) and TailPulse scans its SPL and Token-2022 holdings, scores each position, and produces a portfolio-level risk grade and verdict.
4. **Share Blink / Card** — Any token verdict is available as a Solana Action (Blink) that renders inline on X and other Blink clients, with an optional 0-SOL Memo transaction that timestamps the attestation on-chain. A 1200×675 PNG share card can also be exported from the UI.

## Quick start

Zero dependencies — Python 3.12 standard library only, single-file frontend.

```bash
git clone https://github.com/xiaokui798/tailpulse-solana
cd tailpulse-solana
cp .env.example .env   # optional: add your CoinGecko API key
python3 server.py
```

Then open http://localhost:8080 (or the port printed on startup).

### `.env.example`

```bash
# CoinGecko API key (optional but recommended).
# With a Pro/Analyst key, TailPulse uses the CoinGecko Pro onchain API.
# Without a key, it falls back to the public GeckoTerminal API (lower rate limits).
COINGECKO_API_KEY=

# Solana mainnet RPC endpoint (optional; defaults to the public mainnet-beta RPC).
# Use your own endpoint for higher rate limits.
SOLANA_RPC_URL=https://api.mainnet-beta.solana.com

# Port for the local server (optional, default 8080).
TAILPULSE_PORT=8080
```

Never commit a real API key. `.env` is git-ignored; only `.env.example` (no real keys) is in the repo.

## How CoinGecko API is used

CoinGecko is the market-data layer — it powers pool discovery, ranking, and market context for every risk verdict. TailPulse runs in dual mode: with a CoinGecko Pro/Analyst key it calls the CoinGecko Pro onchain API; without a key it falls back to the public GeckoTerminal API with the same endpoint shapes. Endpoints used:

- `GET /networks/solana/trending_pools` — the Trending tab of the momentum board: pool name, DEX, base token, price, 24h price change, 24h volume, reserve (liquidity), and buy/sell transaction counts.
- `GET /networks/solana/new_pools` — the New tab: freshly created pools, where rug risk is highest and early visibility matters most.
- `GET /networks/solana/tokens/{mint}` — single-token market context for the audit view: price, liquidity, 24h volume, and the deepest pool, used for the Vol/Liq wash-risk signal.
- `GET /networks/solana/tokens/multi/{mints}` — batch market data for wallet holdings, so a full SPL portfolio scan prices up to 60 positions in two requests and ranks the Top 10 by USD value for deep on-chain audit.
- `GET /api/v3/simple/price?ids=solana&vs_currencies=usd` (CoinGecko v3 API) — live SOL/USD spot price used to value native SOL balances alongside SPL holdings in the wallet risk scan.

Derived signals computed server-side from this data: momentum score, Vol/Liq ratio, wash-risk flag (Vol/Liq > 15), and board summary stats (median liquidity, wash-risk count, high-momentum count). Responses are cached briefly server-side to respect rate limits.

On-chain data powered by [GeckoTerminal](https://www.geckoterminal.com?utm_source=tailpulse&utm_medium=referral) / CoinGecko API. Attribution is shown next to the pool data in the UI, per the CoinGecko attribution guide.

## How Solana is used

Solana is the verification and distribution layer — ground truth for risk, and Blinks for sharing. All reads are direct Solana mainnet JSON-RPC calls from the backend:

- `getAccountInfo` — reads the mint account to determine Mint Authority, Freeze Authority, decimals, supply, owning program (SPL Token vs Token-2022), and Token-2022 extensions.
- `getTokenLargestAccounts` — largest token accounts for top-10 holder concentration.
- `getBalance` — SOL balance shown in the wallet scan.
- `getTokenAccountsByOwner` — enumerates a wallet's holdings under both the SPL Token and Token-2022 programs.
- `getMultipleAccounts` — batch-reads mint accounts for all wallet holdings in a few requests during the portfolio scan.
- `getLatestBlockhash` — builds the attestation transaction returned by the Action POST endpoint.

**Solana Actions / Blinks (spec 2.4):** `actions.json` at the domain root maps paths to the Action API. `GET /api/actions/token/{mint}` returns the Action card (icon, title, description, label, linked actions) with the live risk verdict; responses carry CORS headers plus `X-Action-Version: 2.4` and `X-Blockchain-Ids: solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp` (mainnet). The POST endpoint returns a **0-SOL Memo transaction**: signing it writes the verdict attestation (mint, score, grade, timestamp) on-chain via the Memo program, so a shared warning is timestamped and verifiable. No funds move; the only cost is the standard network fee.

On-chain mint/holder inspection via Solana Mainnet RPC — this data is labeled as such in the UI and is not attributed to CoinGecko.

## Architecture

- **Backend**: zero-dependency Python 3.12 (standard library `http.server`), serving the API and the frontend from one process.
- **Frontend**: single-file HTML/CSS/vanilla JS terminal UI — momentum board, token audit, wallet scanner, Blink preview, Canvas PNG card export.
- **Data flow**: CoinGecko/GeckoTerminal for market data → Solana RPC for on-chain verification → rule-based transparent risk engine → UI, Blinks, and PNG cards.

## Data limitations (honest statement)

- **Top-10 concentration is an upper-bound estimate.** `getTokenLargestAccounts` returns token accounts, which include liquidity-pool vaults and exchange wallets, not just end holders. TailPulse labels it as such in the UI; true insider concentration may be lower.
- **The risk score is a heuristic, not a guarantee.** It weights observable signals (authorities, extensions, concentration, liquidity, wash-risk). A low score does not mean a token is safe, and a high score does not prove malicious intent.
- **Market data can lag or be manipulated.** Pool volume and liquidity come from DEX data via CoinGecko/GeckoTerminal; wash trading can inflate volume, which is exactly why the Vol/Liq wash-risk flag exists — but it is a signal, not proof.
- **Public RPC rate limits apply.** Without a dedicated RPC endpoint, large wallet scans may be slower or partially throttled.
- TailPulse is an analytics tool, not financial advice. Always verify before trading.

## Built during the hackathon

TailPulse was built from scratch during the Long Tail build window (December 2026) for the Analytics, Data & Media track.

---
