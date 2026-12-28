"""
Automated NSE Multi-Timeframe Stock Screener, 6-Month Backtester & Static 8-Page Dashboard.

Thin entrypoint delegating to the modular `scanner/` package and `web/` frontend assets:
  - scanner/config.py     : env configuration, timeframes, strategy knobs, health state
  - scanner/data.py       : universe loading, yfinance batching, parquet cache, closed-bar resampling
  - scanner/indicators.py : Pine-compatible indicators & signal state machine
  - scanner/backtest.py   : compounded/M2M backtest engine & bt_summary / bt_trades I/O
  - scanner/metals.py     : cached Gold/Silver macro drivers & sanitized RSS news
  - scanner/notify.py     : de-duplicated Telegram alerts & health telemetry
  - scanner/render.py     : static HTML dashboard bundler (inlines web/* into index.html)
  - scanner/cli.py        : RUN_MODE=scan | backtest | full orchestrator

Pages in index.html: Screener, Backtest, Universe, Gold, Silver, Trades, Guide, Changelog.
"""
from __future__ import annotations

from scanner.backtest import backtest_signals, compact_tf_summary
from scanner.cli import build_payload, main
from scanner.indicators import compute_signals
from scanner.render import build_html

__all__ = [
    "backtest_signals",
    "build_html",
    "build_payload",
    "compact_tf_summary",
    "compute_signals",
    "main",
]

if __name__ == "__main__":
    main()
