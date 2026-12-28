"""Configuration, environment parsing, timeframe metadata, and run-health state."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent
TICKERS_FILE = BASE_DIR / "Tickers.txt"
UNIVERSE_FILE = BASE_DIR / "universe.csv"
WEB_DIR = BASE_DIR / "web"
OUTPUT_HTML = Path(os.getenv("OUTPUT_HTML", BASE_DIR / "index.html"))
STATE_FILE = BASE_DIR / "alert_state.json"
BT_TRADES_DIR = Path(os.getenv("BT_TRADES_DIR", BASE_DIR / "bt_trades"))
BT_SUMMARY_FILE = Path(os.getenv("BT_SUMMARY_FILE", BASE_DIR / "bt_summary.json"))

# 0 (default): write compact per-stock JSON files to bt_trades/<TICKER>.json (fast GitHub Pages lazy-load)
# 1: embed all trade logs directly inside index.html (large single file for local file:// use)
EMBED_BT_TRADES = os.getenv("EMBED_BT_TRADES", "0") == "1"

TOP_PER_BUCKET = int(os.getenv("TOP_PER_BUCKET", "0") or 0)        # 0 = all rows
ONLY_PASSING_GATE = os.getenv("ONLY_PASSING_GATE", "0") == "1"     # ROE>10% & D/E<1.5
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# Fetch settings (tuned for ~500 NSE stocks on GitHub Actions)
PERIOD_30M = os.getenv("PERIOD_30M", "60d")   # Yahoo Finance max for 30m is 60d
PERIOD_1H = os.getenv("PERIOD_1H", "1y")      # Yahoo Finance max for 1h is 730d
PERIOD_1D = os.getenv("PERIOD_1D", "5y")      # Gives warm EMA200 on 1D/1W & ~60 bars on 1M
BATCH_SIZE = max(1, int(os.getenv("BATCH_SIZE", "50") or 50))

# --- Incremental OHLCV cache ---
INCREMENTAL_FETCH = os.getenv("INCREMENTAL_FETCH", "1") != "0"
FULL_REFRESH = os.getenv("FULL_REFRESH", "0") == "1"
FULL_REFRESH_DAYS = float(os.getenv("FULL_REFRESH_DAYS", "7") or 7)
CACHE_DIR = Path(os.getenv("DATA_CACHE_DIR", BASE_DIR / "data_cache"))
CACHE_VERSION = 1
ADJ_TOLERANCE = float(os.getenv("ADJ_TOLERANCE", "0.01") or 0.01)  # overlap Close mismatch => split/bonus => refetch
BATCH_RETRIES = max(1, int(os.getenv("BATCH_RETRIES", "3") or 3))
BATCH_SLEEP = float(os.getenv("BATCH_SLEEP", "0.5") or 0.5)
ALLOW_PARTIAL_BAR = os.getenv("ALLOW_PARTIAL_BAR", "0") == "1"
DEFAULT_ALLOC = float(os.getenv("DEFAULT_ALLOC", "10000") or 10000)
BACKTEST_MONTHS = int(os.getenv("BACKTEST_MONTHS", "6") or 6)

# RUN_MODE: scan | backtest | full
RUN_MODE = (os.getenv("RUN_MODE", "full") or "full").strip().lower()
if RUN_MODE not in {"scan", "backtest", "full"}:
    RUN_MODE = "full"
DO_SCAN = RUN_MODE in {"scan", "full"}
DO_BACKTEST = RUN_MODE in {"backtest", "full"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scanner")

# Primary timeframe used for Telegram alerts (maps env INTERVAL cleanly).
# NOTE: "1m" (1-minute) is intentionally NOT aliased to "1M" (monthly) to avoid silent misconfiguration.
_TF_ALIAS = {
    "30m": "30m", "30": "30m",
    "1h": "1h", "60m": "1h",
    "2h": "2h", "4h": "4h",
    "1d": "1D", "8h": "1D", "d": "1D",
    "1wk": "1W", "1w": "1W", "w": "1W",
    "1mo": "1M", "mo": "1M",
}


def resolve_alert_timeframe(raw_interval: str) -> str:
    key = (raw_interval or "1d").strip().lower()
    if key == "1m":
        log.warning("INTERVAL='1m' (1-minute) is not supported; defaulting to '1D'. Use '1mo' for monthly.")
        return "1D"
    if key not in _TF_ALIAS:
        log.warning("Unrecognized ALERT_TIMEFRAME/INTERVAL=%r; defaulting to '1D'.", raw_interval)
        return "1D"
    return _TF_ALIAS[key]


_RAW_INTERVAL = os.getenv("ALERT_TIMEFRAME") or os.getenv("INTERVAL", "1d")
ALERT_TIMEFRAME = resolve_alert_timeframe(_RAW_INTERVAL)

try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))

# --- Strategy inputs (env-overridable; Pine defaults preserved) ---
MIN_BUY_SCORE = int(os.getenv("MIN_BUY_SCORE", "3") or 3)
MIN_SELL_SCORE = int(os.getenv("MIN_SELL_SCORE", "2") or 2)
INCLUDE_EARLY_BUY = os.getenv("INCLUDE_EARLY_BUY", "1") != "0"
INCLUDE_EARLY_SELL = os.getenv("INCLUDE_EARLY_SELL", "1") != "0"
DEDUPE_MOM_ROC = os.getenv("DEDUPE_MOM_ROC", "0") == "1"      # 1 = count Momentum & ROC as max 1 pt instead of 2
TREND_FILTER_EMA = os.getenv("TREND_FILTER_EMA", "0") == "1"  # 1 = only allow BUY when Close > EMA200

# --- Fast incremental tail fetch, metals cache, holiday calendar & alert filtering ---
FAST_INTRADAY_TAIL = os.getenv("FAST_INTRADAY_TAIL", "1") != "0"
FETCH_METALS = os.getenv("FETCH_METALS", "1") != "0"
METALS_CACHE_TTL_MIN = max(0, int(os.getenv("METALS_CACHE_TTL_MIN", "60") or 60))
METALS_INDIA_DUTY_PCT = float(os.getenv("METALS_INDIA_DUTY_PCT", "15") or 15)
METALS_INDIA_GST_PCT = float(os.getenv("METALS_INDIA_GST_PCT", "3") or 3)
SKIP_HOLIDAY = os.getenv("SKIP_HOLIDAY", "1") == "1"
HOLIDAYS_FILE = Path(os.getenv("HOLIDAYS_FILE", BASE_DIR / "nse_holidays.json"))
WATCHLIST_FILE = Path(os.getenv("WATCHLIST_FILE", BASE_DIR / "watchlist.txt"))
WATCHLIST_TICKERS = os.getenv("WATCHLIST_TICKERS", "")
ALERT_RULE = (os.getenv("ALERT_RULE", "all") or "all").strip().lower()  # all | confluence | watchlist | best_tf
ALERT_MIN_CONFLUENCE = max(2, int(os.getenv("ALERT_MIN_CONFLUENCE", "4") or 4))

# --- Cost/slippage, stop-loss & anti-whipsaw controls for backtest ---
COST_PCT = float(os.getenv("COST_PCT", "0") or 0)               # round-trip % (brokerage+STT+slippage), e.g. 0.20
SL_PCT = float(os.getenv("SL_PCT", "0") or 0)                   # e.g. 3.0 = fixed 3% hard stop below entry
TRAILING_SL_PCT = float(os.getenv("TRAILING_SL_PCT", "0") or 0) # e.g. 5.0 = trailing stop below peak
SL_ATR_MULT = float(os.getenv("SL_ATR_MULT", "0") or 0)         # e.g. 2.0 = 2x ATR(14) volatility trailing stop
SL_USE_SUPERTREND = os.getenv("SL_USE_SUPERTREND", "0") == "1"  # 1 = exit immediately when Supertrend turns bearish
SL_INTRABAR = os.getenv("SL_INTRABAR", "0") == "1"              # 1 = trigger SL on bar Low / track peak with High
MIN_HOLD_BARS = max(0, int(os.getenv("MIN_HOLD_BARS", "0") or 0))
COOLDOWN_BARS = max(0, int(os.getenv("COOLDOWN_BARS", "0") or 0))

EMA_FAST, EMA_SLOW = 50, 200
ADX_LEN, ADX_MIN = 14, 20.0
ST_FACTOR, ST_ATR_PERIOD = 3.0, 10
SCORE_CAP = 5.0

TIMEFRAMES: list[dict[str, Any]] = [
    {
        "id": "30m",
        "label": "30m",
        "lookbacks": ["Now", "-30m", "-1h", "-1.5h"],
        "min_bars": 60,
        "bt_window": "60d (Yahoo limit)",
        "note": "Yahoo Finance limits 30m history to the last 60 days",
    },
    {
        "id": "1h",
        "label": "1h",
        "lookbacks": ["Now", "-1h", "-2h", "-3h"],
        "min_bars": 60,
        "bt_window": f"{BACKTEST_MONTHS}mo",
        "note": "Native 60m bars (1y fetched for EMA200 warmup)",
    },
    {
        "id": "2h",
        "label": "2h",
        "lookbacks": ["Now", "-2h", "-4h", "-6h"],
        "min_bars": 60,
        "bt_window": f"{BACKTEST_MONTHS}mo",
        "note": "Resampled from 1h (NSE sessions: 09:15, 11:15, 13:15 IST)",
    },
    {
        "id": "4h",
        "label": "4h",
        "lookbacks": ["Now", "-4h", "-8h"],
        "min_bars": 60,
        "bt_window": f"{BACKTEST_MONTHS}mo",
        "note": "Resampled from 1h (NSE sessions: 09:15, 13:15 IST)",
    },
    {
        "id": "1D",
        "label": "1D",
        "lookbacks": ["Now", "-1D", "-2D", "-3D"],
        "min_bars": 60,
        "bt_window": f"{BACKTEST_MONTHS}mo",
        "note": "Daily closed bars (5y fetched for EMA200 warmup)",
    },
    {
        "id": "1W",
        "label": "1W",
        "lookbacks": ["Now", "-1W", "-2W"],
        "min_bars": 50,
        "bt_window": f"{BACKTEST_MONTHS}mo",
        "note": "Weekly bars (W-FRI) resampled from 1D (closed weeks only)",
    },
    {
        "id": "1M",
        "label": "1M",
        "lookbacks": ["Now", "-1M", "-2M"],
        "min_bars": 20,
        "bt_window": f"{BACKTEST_MONTHS}mo",
        "note": "Monthly bars resampled from 1D (closed months only, up to 5y)",
    },
]
TF_MAP = {tf["id"]: tf for tf in TIMEFRAMES}

ERROR_ALERT_COOLDOWN_MIN = int(os.getenv("ERROR_ALERT_COOLDOWN_MIN", "120") or 120)
HEALTH: dict[str, Any] = {
    "status": "ok",
    "fetch": {},
    "tf_stats": {},
    "issues": [],
    "elapsed_s": 0.0,
}


def reset_health() -> None:
    HEALTH["status"] = "ok"
    HEALTH["fetch"] = {}
    HEALTH["tf_stats"] = {}
    HEALTH["issues"] = []
    HEALTH["elapsed_s"] = 0.0


def add_issue(
    severity: str,
    code: str,
    title: str,
    detail: str,
    fix: str,
    tickers: list[str] | None = None,
) -> None:
    HEALTH["issues"].append({
        "severity": severity,  # "error" | "warn" | "info"
        "code": code,
        "title": title,
        "detail": detail,
        "fix": fix,
        "tickers": (tickers or [])[:25],
        "ticker_count": len(tickers or []),
    })
    if severity == "error":
        HEALTH["status"] = "error"
    elif severity == "warn" and HEALTH["status"] == "ok":
        HEALTH["status"] = "warn"


def is_nse_market_open(now_ist: datetime) -> bool:
    return now_ist.weekday() < 5 and (9, 15) <= (now_ist.hour, now_ist.minute) <= (15, 45)
