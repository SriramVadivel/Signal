# Signal — NSE Multi-Timeframe Screener, Backtester & Dashboard

Automated NSE equity screener, 6-month backtester, Qatar-focused 22K Gold tracker (QAR/USD/INR), optional **INDstocks (INDmoney) live-data & trading bridge**, and **8-page dashboard** (`index.html`).

**Pages:** Screener · Backtest · Universe · Gold · Broker (INDstocks) · Trades · Guide · Changelog

## Project Structure

```text
main.py                 # Thin entrypoint (python main.py)
build_universe.py       # Refreshes NIFTY 500 universe.csv & Tickers.txt
nse_holidays.json       # NSE equity trading holidays (2026 & 2027)
scanner/
  config.py             # Env configuration, timeframes, strategy knobs, health state
  data.py             # Universe loading, yfinance batching, parquet cache, closed-bar resampling
  indicators.py         # Pine-compatible indicators (RSI, DMI/ADX, Supertrend) & signal scoring
  backtest.py           # Compounded equity, M2M drawdown, numpy-accelerated backtest engine
  metals.py             # Cached Gold macro drivers, QAR=X/INR=X FX, GSR & sanitized RSS news fetcher
  notify.py             # De-duplicated Telegram alerts & structured run-health alerts
  render.py             # Bundles web/* assets + JSON payload into self-contained index.html
  cli.py                # RUN_MODE=scan | backtest | full orchestrator
web/
  index.template.html   # Dashboard HTML shell
  styles.css            # Dark-mode styling
  app.js                # Frontend state, filters, charts, trade journal, Qatar 22K gold planner (QAR/USD/INR)
tests/                  # pytest unit tests
```

## Quick Start

```bash
pip install -r requirements.txt
RUN_MODE=full python main.py
```

## INDstocks (INDmoney) Live Data & Trading Bridge

All 7 existing analysis pages continue to work directly on static GitHub Pages. To connect to your INDstocks account for live quotes, 5-level depth, funds, Demat holdings, positions, margin, and orders:

```bash
cp .env.example .env
python server.py
# Open http://127.0.0.1:8787/#broker
```

- **Token security:** Tokens are held in **server RAM only** (never committed or stored in browser `localStorage`). Tokens expire daily at **07:00 IST**.
- **Static IP rule:** Per INDstocks docs / `NSE/INVG/67858`, live order placement/modify/cancel requires a whitelisted static IPv4/IPv6. Read-only endpoints (quotes, historical, profile, funds, holdings, positions) work without it.
- **Safety defaults:** `INDSTOCKS_LIVE_TRADING=0` (Dry-Run Preview only) and `INDSTOCKS_MAX_ORDER_VALUE=50000`. Set `INDSTOCKS_LIVE_TRADING=1` only on your whitelisted host when ready to submit real orders.

Run tests and JS syntax checks:

```bash
pip install pytest
python -m pytest -q
node --check web/app.js
```

## Key Environment Variables

| Variable | Default | Description |
|---|---|---|
| `RUN_MODE` | `full` | `scan` (signals + Telegram + `index.html`), `backtest` (`bt_summary.json` + `bt_trades/`), or `full` |
| `INTERVAL` / `ALERT_TIMEFRAME` | `1d` | Alert timeframe: `30m`, `1h`, `2h`, `4h`, `1d`, `1w`, `1mo` (`1m` is rejected to avoid monthly ambiguity) |
| `ALLOW_PARTIAL_BAR` | `0` | `0` strictly drops incomplete `30m`, `1h`, `2h`, `4h`, `1D`, `1W`, and `1M` bars |
| `COST_PCT` | `0` (`0.20` in CI) | Round-trip transaction cost % (brokerage + STT + slippage); open M2M trades incur half-cost |
| `MIN_BUY_SCORE` / `MIN_SELL_SCORE` | `3` / `2` | Signal entry/exit score thresholds |
| `INCLUDE_EARLY_BUY` / `INCLUDE_EARLY_SELL` | `1` / `1` | Toggle early convergence points |
| `DEDUPE_MOM_ROC` | `0` | `1` counts Momentum(10) and ROC(9) as max 1 combined point instead of 2 |
| `TREND_FILTER_EMA` | `0` | `1` gates `BUY` signals on `Close > EMA200` |
| `SL_PCT` / `TRAILING_SL_PCT` / `SL_ATR_MULT` | `0` | Hard, trailing %, or ATR(14) stop-loss |
| `SL_USE_SUPERTREND` | `0` | `1` exits immediately when Supertrend turns bearish |
| `SL_INTRABAR` | `0` | `1` evaluates stops on bar `Low`, tracks trailing peak with `High`, fills gap-downs at `Open` |
| `MIN_HOLD_BARS` / `COOLDOWN_BARS` | `0` / `0` | Anti-whipsaw minimum hold & post-stop cooldown bars |
| `METALS_CACHE_TTL_MIN` | `60` | Cache TTL (minutes) for Gold, FX (`QAR=X`/`INR=X`) OHLCV & RSS headlines |
| `EMBED_BT_TRADES` | `0` | `1` embeds all trade logs inside `index.html` for local `file://` usage |
| `ALERT_RULE` | `all` | `all` \| `confluence` \| `watchlist` \| `best_tf` |

## GitHub Actions Workflows

- **`scan_30min.yml`** — Runs every 30 min during NSE hours (`09:47–15:17 IST`) + close run (`15:40 IST`).
- **`Backtest_Scan.yml`** — Runs once daily post-close (`16:30 IST`) with `FULL_REFRESH=1` and `COST_PCT=0.20`, archives snapshots as 30-day workflow artifacts (no `backups/` committed to git), and persists `alert_state.json`.
- **`build_universe.yml`** — Refreshes NIFTY 500 `universe.csv` and `Tickers.txt` on the 1st of each month.
- **`tests.yml`** — Runs `pytest` and `node --check web/app.js` on pushes/PRs.

Both `scan_30min.yml` and `Backtest_Scan.yml` share the `stock-pipeline` concurrency group to prevent `git push` and cache-pruning races.

## Optional: Move Generated Output off `main`

To stop daily `index.html` and `bt_trades/` commits from growing `main`'s git history, you can publish generated files to a `gh-pages` branch (or deploy via `actions/deploy-pages@v4`) and switch **Settings → Pages → Source** to match.

## Maintenance Note

`requirements.txt` pins exact versions for reproducible builds. Periodically bump `yfinance` if Yahoo Finance changes its API response format.
