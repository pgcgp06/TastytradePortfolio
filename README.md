# Options Diary

A local, single-file dashboard that pulls your Tastytrade positions and buying
power via the official API, then screens a watchlist for new trade candidates:
**option trades** (max 8) with a mechanical, Tastytrade-style methodology, and
**directional stock positions** (max 3) with a macro-first, Druckenmiller-style one.
Each run is also recorded in a local trade journal. The dashboard UI is in Portuguese.

The connection is **read-only**: nothing here sends, changes or cancels orders.

> **Educational tool, not investment advice.** All analysis runs locally in your
> browser from the data you provide. Always confirm against live quotes before trading.

## Screenshots

*(The screenshots show an earlier version of the UI.)*

New-trade candidates — the best-fitting strategy per name, with concrete strikes,
sizing and a management plan. The **/VX** you enter tilts the ranking (shown as the
regime label). *Sample data.*

![New trade candidates](docs/candidates.png)

<details>
<summary>Full dashboard — risk read, buying-power deployment, positions, management actions & candidates</summary>

![Dashboard overview](docs/screenshot.png)

</details>

## What it does

- **Authenticates** to the Tastytrade API with OAuth2 (refresh token).
- **Pulls** your open positions, live marks and buying power for the selected account.
- **Tells you what to do today**, most urgent first: tested short strikes, positions at
  50% of max profit, short premium at 21 DTE.
- **Groups** option legs into strategies (verticals, strangles, iron condors, butterflies,
  ratio spreads, calendars, diagonals, PMCCs) so risk and buying power reflect the
  combined structure. Defined risk = worst payoff at expiration; a strangle uses the
  larger side plus the other side's premium (Reg-T).
- **Shows** open P&L in dollars and estimated greeks: SPY beta-weighted delta, daily
  theta and vega. They are computed locally (Black-Scholes) from each option's mark.
- **Warns when prices are old.** DTE always counts from today; prices don't.
- **Screens** your Tastytrade watchlists for option candidates (max 8) by IVR, IV,
  liquidity, earnings and 52-week range, and picks **one of 5 strategies**: Short Strangle,
  Short Put, Put Credit Spread, Call Credit Spread, Iron Condor.
- **Prices them on the real chain** (up to 60 names): expiration near 45 DTE and before
  earnings, actual strikes, credit and bid/ask. Iron condors must collect 1/3 of the width
  and verticals 1/4. A 16Δ condor with 1σ wings collects only ~15%, so the search narrows
  the wings and, if needed, moves the shorts from 16Δ up to 25Δ. Without a usable chain
  the card falls back to an IV estimate and says so.
- **Estimates the next earnings** when the feed still shows the last one (+91 days, marked
  "est.", with a 7-day margin). Dates older than 120 days count as unknown.

All thresholds are in the `RULES` block at the top of the script in
`dashboard-template.html`; the chain limits are at the top of `tastytrade_portfolio.py`.

- **Proposes directional stock ideas separately** — up to **3** candidates, screened
  the Druckenmiller way rather than the premium way: pullback from the 52-week high,
  structure still intact, liquidity, earnings clear, beta weighed against the /VX
  regime, and one name per theme. Each card carries the vehicle (buy the shares, or
  get paid to wait with a ~30Δ put when IVR > 30; shorts only through ETFs), the
  invalidation level, and a **sizing ladder** — probe / core / high conviction — whose
  dollar size is derived from that invalidation level and capped by the volatility
  regime. The dashboard never writes the thesis: it demands the 18-month sentence
  before any entry is considered valid.

The two sleeves are kept apart on purpose. Premium selling is mechanical, small and
non-directional (close at 50%, roll at 21 DTE); the stock sleeve is a small number of
directional positions with no fixed profit target, cut when the thesis breaks.

## Requirements

- **Python 3.9+** (standard library only — nothing to install).
- A Tastytrade **personal OAuth application** + grant (refresh token).
  See <https://developer.tastytrade.com/oauth/>.

## Setup & usage

```bash
py tastytrade_portfolio.py          # Windows
python3 tastytrade_portfolio.py     # macOS / Linux (or double-click correr.command on macOS)
```

Options (all optional — useful for scheduled or non-interactive runs):

| Flag | Effect |
|---|---|
| `--account 5WX12345` | use this account instead of asking |
| `--vx 17.5` | use this /VX level instead of reading it from the API |
| `--no-open` | don't open the browser |
| `--no-chains` | skip option chains: faster, estimates only |
| `--no-journal` | don't record this run |
| `--book path.xlsx` | location of `Trading_book.xlsx` (default: the parent folder) |
| `--env-file path/.env` | read `TASTYTRADE_CLIENT_SECRET` / `TASTYTRADE_REFRESH_TOKEN` from a KEY=VALUE file |

1. **Credentials** come from the `TASTYTRADE_CLIENT_SECRET` / `TASTYTRADE_REFRESH_TOKEN`
   environment variables (or `--env-file`) when set. Otherwise the **first run** asks
   for your OAuth *client secret* and *refresh token* and stores them in `oauth.json`
   outside this repo — `%LOCALAPPDATA%\TastytradePortfolio\` on Windows,
   `~/Library/Application Support/TastytradePortfolio/` on macOS,
   `~/.config/TastytradePortfolio/` on Linux — so later runs are non-interactive.
   The refresh token doesn't expire — revoke it on the site anytime.
2. Pick your account; the script fetches positions, buying power, and your
   watchlists with the metrics the screen needs.
3. **/VX** comes from the API: front monthly future, or the VIX index. It only asks if both fail.
4. It writes and opens **`dashboard.html`** with your data — positions *and*
   screened candidates — embedded.

### Trade journal

Each run saves positions, balances, /VX and the day's IVR to a SQLite database, imports new
transactions (the first run goes back to 2018), pairs openings with closings (FIFO) and
computes realized P&L with commissions and fees. The database lives in the same folder as
`oauth.json`, outside OneDrive, and a copy of the trades goes to `diario_trades.csv`.

`Trading_book.xlsx` is only ever **read**. Trades are matched to it by symbol, open date and
legs; anything ambiguous is listed as a difference, never guessed.

```bash
python3 diario.py listar                                # open trades in the book
python3 diario.py nota 219 --entrada "why I got in"
python3 diario.py nota 219 --saida "why I got out"
python3 diario.py exportar                              # rewrite the CSV
```

### Every weekday morning (macOS)

Double-click `instalar-rotina.command` to build the dashboard at 10:30 on weekdays; it tests
itself once and tells you the result. `desinstalar-rotina.command` turns it off.

### Uploading a CSV instead

To score a list that isn't in your Tastytrade watchlists, click **Carregar watchlist
CSV**. Any CSV with a `Symbol` column works; recognised columns
(case/spacing-insensitive): `Mid` / `Mid/Price` / `Price`, `IV Rank`, `IV Idx`
(raw IV — needed for concrete strike estimates), `Liquidity`, `Earnings At`
(`Nov 4`, `2026-11-04` and `11/4/2026` all parse), `Corr SPY`, `52w High`, `52w Low`.
52-week ranges missing from the CSV are filled from the ranges the script embedded.

A **positions** CSV is auto-detected by the same button. It needs `Symbol` plus
either an OCC option symbol (`AAPL 260711P00180000`) or separate `Strike Price`,
`Exp Date` and `Call/Put` columns; `Quantity` (negative = short), `Trade Price`,
`Mark` and `Underlying Last Price` are used when present.

## Files

| File | Purpose |
|---|---|
| `tastytrade_portfolio.py` | API fetcher + dashboard generator |
| `diario.py` | Trade journal: history, transactions, book matching, notes |
| `correr.command` | macOS double-click launcher |
| `instalar-rotina.command` / `desinstalar-rotina.command` | weekday schedule on/off |
| `tests/` | `python3 -m unittest discover tests` and `node --test tests/test_dashboard.js` |
| `dashboard-template.html` | The dashboard UI + analysis engine (source) |
| `dashboard.html` | Generated output with your data — *git-ignored* |
| `portfolio.json` | Your fetched data — *git-ignored* |
| `diario_trades.csv` | Your trades — *git-ignored* |

## Privacy

Your credentials (`Token.txt`, `oauth.json`) and your real broker data
(`portfolio.json`, `dashboard.html`, `diario_trades.csv`) are **git-ignored** and never leave your
machine. The dashboard makes no automatic network calls — it only reads the data
you paste or upload.
