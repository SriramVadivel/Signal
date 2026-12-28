"""
Automated NSE Multi-Timeframe Stock Screener, 6-Month Backtester & Static 4-Page Dashboard.

Signal engine = Python port of the TradingView Pine strategy "Diagnostics - NEW (Fixed)":
  * 5 state-machine indicators (Momentum10/SMA10, ROC9/SMA10, MACD 12/26/9,
    TSI 25/13/13, RSI14/EMA14) -> BELOW/ABOVE SIGNAL -> EARLY / CROSS / EXPAND (+WEAK = 0 pts)
  * + Supertrend(3, 10), EMA50/200 alignment, ADX(14) >= 20 with DI+/DI-
  * score = min(points, 5);  BUY if buy>=3 and buy>sell;  SELL if sell>=2 and sell>buy
  * alerts fire on a NEW BUY / NEW SELL transition on the last closed bar

Timeframes generated: 30m, 1h, 2h, 4h, 1D, 1W, 1M
  * Native Yahoo Finance downloads (3 batched calls instead of 7):
      - 30m (period=60d; Yahoo Finance hard limit for 30m bars)
      - 1h  (period=1y; resampled into NSE session-aligned 2h & 4h bars)
      - 1d  (period=5y; resampled into 1W & 1M bars)
  * Embedded compact JSON payload powers a zero-backend 4-page GitHub Pages dashboard:
      Page 1: Live Multi-Timeframe Screener & Active Trade Controls (localStorage)
      Page 2: 6-Month Backtesting Results (configurable allocation)
      Page 3: Stock Universe (universe.csv)
      Page 4: Trade Journal & Performance Analytics (Export / Import JSON)

Flow: yfinance (batched) -> signals -> Telegram -> index.html                        (RUN_MODE=scan, every 30 min)
      yfinance (batched) -> signals -> backtest -> bt_summary.json + bt_trades/     (RUN_MODE=backtest, daily)
  RUN_MODE=full does both in one run (default when unset, handy for local runs).
Price data is cached in data_cache/ (parquet). Each run only downloads the NEW bars since the last run
(plus a small overlap) and merges them with the cached history - see fetch_interval_cached().
"""
from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

# ----------------------------------------------------------------------------
# Config (env overridable)
# ----------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
TICKERS_FILE = BASE_DIR / "tickers.txt"
UNIVERSE_FILE = BASE_DIR / "universe.csv"
OUTPUT_HTML = Path(os.getenv("OUTPUT_HTML", BASE_DIR / "index.html"))
STATE_FILE = BASE_DIR / "alert_state.json"
BT_TRADES_DIR = Path(os.getenv("BT_TRADES_DIR", BASE_DIR / "bt_trades"))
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
# INCREMENTAL_FETCH=1 : download only new bars and merge with data_cache/ (0 = always full download)
# FULL_REFRESH=1      : ignore the cache and re-download everything (then re-seed the cache)
# FULL_REFRESH_DAYS   : automatic full refresh when the last full download is older than this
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
# RUN_MODE:
#   scan     -> signals + Telegram alerts + index.html. NO backtest simulation, no bt_* writes.
#   backtest -> backtest only: writes bt_summary.json + bt_trades/*.json. No Telegram, no index.html.
#   full     -> both in one run (default when RUN_MODE is unset, e.g. local runs).
RUN_MODE = (os.getenv("RUN_MODE", "full") or "full").strip().lower()
if RUN_MODE not in {"scan", "backtest", "full"}:
    RUN_MODE = "full"
DO_SCAN = RUN_MODE in {"scan", "full"}
DO_BACKTEST = RUN_MODE in {"backtest", "full"}
BT_SUMMARY_FILE = Path(os.getenv("BT_SUMMARY_FILE", BASE_DIR / "bt_summary.json"))

# Primary timeframe used for Telegram alerts (maps env INTERVAL cleanly)
_TF_ALIAS = {
    "30m": "30m", "30": "30m",
    "1h": "1h", "60m": "1h",
    "2h": "2h", "4h": "4h",
    "1d": "1D", "8h": "1D", "d": "1D",
    "1wk": "1W", "1w": "1W", "w": "1W",
    "1mo": "1M", "1m": "1M", "mo": "1M",
}
_RAW_INTERVAL = os.getenv("ALERT_TIMEFRAME") or os.getenv("INTERVAL", "1d")
ALERT_TIMEFRAME = _TF_ALIAS.get(_RAW_INTERVAL.strip().lower(), "1D")

try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))

# --- Strategy inputs (same defaults as the Pine script; env-overridable) ---
MIN_BUY_SCORE = int(os.getenv("MIN_BUY_SCORE", "3") or 3)
MIN_SELL_SCORE = int(os.getenv("MIN_SELL_SCORE", "2") or 2)
# --- Fast incremental tail fetch, holiday calendar & alert filtering ---
FAST_INTRADAY_TAIL = os.getenv("FAST_INTRADAY_TAIL", "1") != "0"
FETCH_METALS = os.getenv("FETCH_METALS", "1") != "0"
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
TRAILING_SL_PCT = float(os.getenv("TRAILING_SL_PCT", "0") or 0) # e.g. 5.0 = trailing stop below peak close
SL_ATR_MULT = float(os.getenv("SL_ATR_MULT", "0") or 0)         # e.g. 2.0 = 2x ATR(14) volatility trailing stop
SL_USE_SUPERTREND = os.getenv("SL_USE_SUPERTREND", "0") == "1"  # 1 = exit immediately when Supertrend turns bearish
SL_INTRABAR = os.getenv("SL_INTRABAR", "0") == "1"              # 1 = trigger SL on bar Low instead of Close
MIN_HOLD_BARS = max(0, int(os.getenv("MIN_HOLD_BARS", "0") or 0))
COOLDOWN_BARS = max(0, int(os.getenv("COOLDOWN_BARS", "0") or 0))
INCLUDE_EARLY_BUY = True
INCLUDE_EARLY_SELL = True
EMA_FAST, EMA_SLOW = 50, 200
ADX_LEN, ADX_MIN = 14, 20.0
ST_FACTOR, ST_ATR_PERIOD = 3.0, 10
SCORE_CAP = 5.0

# Ordered timeframes displayed across the dashboard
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
        "note": "Weekly bars (W-FRI) resampled from 1D",
    },
    {
        "id": "1M",
        "label": "1M",
        "lookbacks": ["Now", "-1M", "-2M"],
        "min_bars": 20,
        "bt_window": f"{BACKTEST_MONTHS}mo",
        "note": "Monthly bars resampled from 1D (up to 5y history)",
    },
]
TF_MAP = {tf["id"]: tf for tf in TIMEFRAMES}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scanner")

# Structured run-health telemetry (embedded in index.html meta.health & bt_summary.json health)
ERROR_ALERT_COOLDOWN_MIN = int(os.getenv("ERROR_ALERT_COOLDOWN_MIN", "120") or 120)
_HEALTH: dict[str, Any] = {
    "status": "ok",
    "fetch": {},
    "tf_stats": {},
    "issues": [],
    "elapsed_s": 0.0,
}


def _reset_health() -> None:
    _HEALTH["status"] = "ok"
    _HEALTH["fetch"] = {}
    _HEALTH["tf_stats"] = {}
    _HEALTH["issues"] = []
    _HEALTH["elapsed_s"] = 0.0


def _add_issue(
    severity: str,
    code: str,
    title: str,
    detail: str,
    fix: str,
    tickers: list[str] | None = None,
) -> None:
    _HEALTH["issues"].append({
        "severity": severity,  # "error" | "warn" | "info"
        "code": code,
        "title": title,
        "detail": detail,
        "fix": fix,
        "tickers": (tickers or [])[:25],
        "ticker_count": len(tickers or []),
    })
    if severity == "error":
        _HEALTH["status"] = "error"
    elif severity == "warn" and _HEALTH["status"] == "ok":
        _HEALTH["status"] = "warn"


def _is_nse_market_open(now_ist: datetime) -> bool:
    return now_ist.weekday() < 5 and (9, 15) <= (now_ist.hour, now_ist.minute) <= (15, 45)


# ----------------------------------------------------------------------------
# 1. Tickers & Universe Loading
# ----------------------------------------------------------------------------
def normalize_ticker(sym: Any) -> str:
    """Normalize NSE symbols to trimmed uppercase ending with .NS when bare."""
    s = str(sym or "").strip().upper()
    if not s or s.startswith("#") or s == "NAN":
        return ""
    if s.endswith(".NS") or s.endswith(".BO"):
        return s
    # Keep existing Yahoo-style suffixed/index symbols intact
    if "." in s or s.startswith("^"):
        return s
    return f"{s}.NS"


def read_tickers_txt() -> list[str]:
    """Read tickers from Tickers.txt (preferred, matches build_universe.py) with tickers.txt fallback."""
    path = BASE_DIR / "Tickers.txt"
    if not path.exists():
        if TICKERS_FILE.exists():
            path = TICKERS_FILE
        else:
            log.error("Neither Tickers.txt nor tickers.txt found")
            return []

    tickers: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        clean = line.split("#", 1)[0].strip()
        t = normalize_ticker(clean)
        if t:
            tickers.append(t)
    return list(dict.fromkeys(tickers))


def load_nse_holidays() -> dict[str, str]:
    """Load NSE holiday map {YYYY-MM-DD: Holiday Name} from nse_holidays.json."""
    try:
        data = json.loads(HOLIDAYS_FILE.read_text(encoding="utf-8"))
        hols = data.get("holidays", data) if isinstance(data, dict) else {}
        return {str(k).strip(): str(v).strip() for k, v in hols.items()} if isinstance(hols, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def load_watchlist() -> set[str]:
    """Load watchlist symbols from WATCHLIST_TICKERS env var and optional watchlist.txt."""
    out: set[str] = set()
    for part in WATCHLIST_TICKERS.split(","):
        t = normalize_ticker(part)
        if t:
            out.add(t)
    if WATCHLIST_FILE.exists():
        for line in WATCHLIST_FILE.read_text(encoding="utf-8").splitlines():
            clean = line.split("#", 1)[0].strip()
            t = normalize_ticker(clean)
            if t:
                out.add(t)
    return out


def _safe_float(val: Any, digits: int | None = None) -> float | None:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, digits) if digits is not None else f


def _safe_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"true", "1", "yes"}


def load_universe() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load universe.csv rows for Page 3 and ticker metadata lookup."""
    if not UNIVERSE_FILE.exists():
        return [], {}
    df = pd.read_csv(UNIVERSE_FILE)
    rows: list[dict[str, Any]] = []
    lookup: dict[str, dict[str, Any]] = {}
    for _, rec in df.iterrows():
        t = normalize_ticker(rec.get("ticker"))
        if not t:
            continue
        item = {
            "t": t,
            "n": str(rec.get("name") or "").strip(),
            "sec": str(rec.get("industry") or "Other").strip(),
            "cap": str(rec.get("bucket") or "UNCLASSIFIED").strip().upper(),
            "mc": _safe_float(rec.get("mcap_cr"), 1),
            "roe": _safe_float(rec.get("roe"), 4),
            "opm": _safe_float(rec.get("op_margin"), 4),
            "rg": _safe_float(rec.get("rev_growth"), 4),
            "eg": _safe_float(rec.get("earn_growth"), 4),
            "de": _safe_float(rec.get("debt_equity"), 3),
            "pe": _safe_float(rec.get("pe"), 2),
            "mu": int(rec["metrics_used"]) if pd.notna(rec.get("metrics_used")) else None,
            "sc": _safe_float(rec.get("score"), 2),
            "g": _safe_bool(rec.get("passes_gate")),
            "c": None,  # populated with live 1D close price after fetch
        }
        if t not in lookup:
            lookup[t] = item
            rows.append(item)
    return rows, lookup


def read_tickers() -> list[str]:
    """Prefer universe.csv (from build_universe.py); fall back to tickers.txt."""
    if not UNIVERSE_FILE.exists():
        log.info("universe.csv not found - using tickers.txt")
        return read_tickers_txt()

    df = pd.read_csv(UNIVERSE_FILE)
    if ONLY_PASSING_GATE and "passes_gate" in df.columns:
        df = df[df["passes_gate"].astype(str).str.lower() == "true"]
    if "score" in df.columns:
        df = df.sort_values("score", ascending=False, na_position="last")
    if TOP_PER_BUCKET and "bucket" in df.columns:
        df = df.groupby("bucket", sort=False).head(TOP_PER_BUCKET)
    tickers = [normalize_ticker(x) for x in df["ticker"].dropna().tolist()]
    return list(dict.fromkeys([t for t in tickers if t]))


# ----------------------------------------------------------------------------
# 2. Fetch Data & NSE Session-Aligned Resampling
# ----------------------------------------------------------------------------
_BAR_DELTA = {
    "1m": "1min", "2m": "2min", "5m": "5min", "15m": "15min",
    "30m": "30min", "60m": "60min", "90m": "90min", "1h": "60min",
}


def _to_ist_index(idx: pd.DatetimeIndex) -> pd.DatetimeIndex:
    if idx.tz is None:
        return idx.tz_localize("UTC").tz_convert(IST)
    return idx.tz_convert(IST)


def drop_open_bar(df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Remove still-forming last bar so signals evaluate on closed bars (Pine: bar close)."""
    if ALLOW_PARTIAL_BAR or df.empty:
        return df
    idx = df.index
    if not isinstance(idx, pd.DatetimeIndex):
        return df
    now_utc = pd.Timestamp.now(tz="UTC")
    if interval in _BAR_DELTA:
        last_ts = idx[-1] if idx.tz is not None else idx[-1].tz_localize("UTC")
        if last_ts + pd.Timedelta(_BAR_DELTA[interval]) > now_utc:
            return df.iloc[:-1]
    elif interval == "1d":
        now_ist = now_utc.tz_convert(IST)
        last_date = idx[-1].tz_convert(IST).date() if idx.tz is not None else idx[-1].date()
        # NSE cash market closes at 15:30 IST (buffer to 15:35 IST)
        if last_date == now_ist.date() and (now_ist.hour, now_ist.minute) < (15, 35):
            return df.iloc[:-1]
    return df


def _extract_ticker_df(raw: pd.DataFrame, ticker: str, single: bool) -> pd.DataFrame | None:
    """Extract OHLCV DataFrame robustly regardless of yfinance MultiIndex level ordering."""
    if raw is None or raw.empty:
        return None
    df: pd.DataFrame | None = None
    if not isinstance(raw.columns, pd.MultiIndex):
        df = raw if single else None
    else:
        lvl0 = raw.columns.get_level_values(0)
        lvl1 = raw.columns.get_level_values(1)
        if ticker in lvl0:
            df = raw[ticker]
        elif ticker in lvl1:
            df = raw.xs(ticker, axis=1, level=1)
    if df is None or df.empty:
        return None
    needed = ["Open", "High", "Low", "Close", "Volume"]
    if not all(col in df.columns for col in needed):
        return None
    out = df[needed].copy()
    for col in needed:
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["Close"])
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out if not out.empty else None


def fetch_interval_batched(
    tickers: list[str], interval: str, period: str, min_bars: int = 20, start: str | None = None
) -> dict[str, pd.DataFrame]:
    """Chunked, retry-resilient Yahoo Finance OHLCV downloader.
    If `start` (YYYY-MM-DD) is given only bars from that date are requested, otherwise `period` is used."""
    out: dict[str, pd.DataFrame] = {}
    plabel = f"from {start}" if start else period
    dl_range = {"start": start} if start else {"period": period}
    total_chunks = math.ceil(len(tickers) / BATCH_SIZE) if tickers else 0
    chunks_failed = 0
    retries_used = 0
    error_samples: list[str] = []

    for idx_chunk in range(total_chunks):
        chunk = tickers[idx_chunk * BATCH_SIZE: (idx_chunk + 1) * BATCH_SIZE]
        raw = None
        for attempt in range(1, BATCH_RETRIES + 1):
            if attempt > 1:
                retries_used += 1
            try:
                raw = yf.download(
                    chunk if len(chunk) > 1 else chunk[0],
                    **dl_range,
                    interval=interval,
                    group_by="ticker",
                    auto_adjust=False,
                    threads=True,
                    progress=False,
                )
                if raw is not None and not raw.empty:
                    break
                msg = f"chunk {idx_chunk + 1}/{total_chunks} returned empty"
                if len(error_samples) < 5:
                    error_samples.append(msg)
                log.warning(
                    "[%s %s] %s (attempt %d/%d)",
                    interval, plabel, msg, attempt, BATCH_RETRIES,
                )
            except Exception as exc:
                msg = f"chunk {idx_chunk + 1}/{total_chunks}: {type(exc).__name__}: {str(exc)[:120]}"
                if len(error_samples) < 5:
                    error_samples.append(msg)
                log.warning(
                    "[%s %s] chunk %d/%d error (attempt %d/%d): %s",
                    interval, plabel, idx_chunk + 1, total_chunks, attempt, BATCH_RETRIES, exc,
                )
            if attempt < BATCH_RETRIES:
                time.sleep(2.0 * attempt)

        if raw is None or raw.empty:
            chunks_failed += 1
            continue

        single = len(chunk) == 1
        found = 0
        for t in chunk:
            try:
                df = _extract_ticker_df(raw, t, single=single)
                if df is None:
                    continue
                df = drop_open_bar(df, interval)
                if len(df) >= min_bars:
                    out[t] = df
                    found += 1
            except Exception as exc:
                log.warning("%s [%s]: extraction failed: %s", t, interval, exc)

        log.info(
            "[%s %s] chunk %d/%d -> %d/%d tickers ok",
            interval, plabel, idx_chunk + 1, total_chunks, found, len(chunk),
        )
        if idx_chunk + 1 < total_chunks and BATCH_SLEEP > 0:
            time.sleep(BATCH_SLEEP)

    missing = len(tickers) - len(out)
    if missing > 0:
        log.warning("[%s %s] %d/%d tickers missing or insufficient bars", interval, plabel, missing, len(tickers))

    fstat = _HEALTH["fetch"].setdefault(interval, {})
    fstat["chunks_total"] = fstat.get("chunks_total", 0) + total_chunks
    fstat["chunks_failed"] = fstat.get("chunks_failed", 0) + chunks_failed
    fstat["retries_used"] = fstat.get("retries_used", 0) + retries_used
    if error_samples:
        prev_s = fstat.get("error_samples", [])
        fstat["error_samples"] = (prev_s + error_samples)[:6]
    return out


# ----------------------------------------------------------------------------
# Incremental OHLCV cache: download only NEW bars, merge with stored history
# ----------------------------------------------------------------------------
_OHLCV = ["Open", "High", "Low", "Close", "Volume"]
# limit_days: Yahoo's max look-back for the interval | overlap_days: bars re-downloaded to repair the last
# (previously forming) bar and to verify prices haven't been adjusted | cohort_gap_days: older than the rest => full
_INTERVAL_CFG: dict[str, dict[str, Any]] = {
    "30m": {"limit_days": 57, "overlap_days": 2, "cohort_gap_days": 4},
    "1h":  {"limit_days": 700, "overlap_days": 2, "cohort_gap_days": 4},
    "1d":  {"limit_days": None, "overlap_days": 7, "cohort_gap_days": 10},
}


def _period_days(period: str) -> int:
    m = re.fullmatch(r"\s*(\d+)\s*(d|wk|mo|y)\s*", period.lower())
    if not m:
        return 3650
    n, unit = int(m.group(1)), m.group(2)
    return n * {"d": 1, "wk": 7, "mo": 31, "y": 366}[unit]


def _utc(ts: Any) -> pd.Timestamp:
    ts = pd.Timestamp(ts)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _cache_paths(interval: str) -> tuple[Path, Path]:
    return CACHE_DIR / f"ohlcv_{interval}.parquet", CACHE_DIR / f"ohlcv_{interval}.json"


def _load_cache(interval: str, period: str) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    pq, mf = _cache_paths(interval)
    if not (pq.exists() and mf.exists()):
        return {}, {}
    try:
        meta = json.loads(mf.read_text(encoding="utf-8"))
        if meta.get("version") != CACHE_VERSION or meta.get("period") != period:
            log.info("[%s] cache ignored (version/period changed)", interval)
            return {}, {}
        flat = pd.read_parquet(pq)
        out: dict[str, pd.DataFrame] = {}
        for t, g in flat.groupby("ticker", sort=False):
            ts = pd.to_datetime(g["ts"].to_numpy(dtype="int64"), unit="ns")
            tz = str(g["tz"].iloc[0])
            if tz:
                ts = ts.tz_localize("UTC").tz_convert(tz)
            df = g[_OHLCV].astype("float64").copy()
            df.index = ts
            out[str(t)] = df.sort_index()
        return out, meta
    except Exception as exc:  # corrupt / incompatible cache must never break the run
        log.warning("[%s] cache unreadable (%s) - falling back to full download", interval, exc)
        return {}, {}


def _save_cache(interval: str, period: str, frames: dict[str, pd.DataFrame], full_at: str) -> None:
    if not frames:
        return
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        parts = []
        for t, df in frames.items():
            idx = df.index
            tz = str(idx.tz) if idx.tz is not None else ""
            ts = idx.tz_convert("UTC").tz_localize(None) if idx.tz is not None else idx
            part = df[_OHLCV].copy()
            part.insert(0, "tz", tz)
            part.insert(0, "ts", ts.as_unit("ns").asi8)
            part.insert(0, "ticker", t)
            parts.append(part.reset_index(drop=True))
        pq, mf = _cache_paths(interval)
        tmp = pq.with_suffix(".tmp")
        pd.concat(parts, ignore_index=True).to_parquet(tmp, index=False, compression="zstd")
        os.replace(tmp, pq)
        mf.write_text(json.dumps({
            "version": CACHE_VERSION, "period": period, "full_at": full_at,
            "saved_at": datetime.now(timezone.utc).isoformat(), "tickers": len(frames),
        }), encoding="utf-8")
    except Exception as exc:
        log.warning("[%s] could not write cache: %s", interval, exc)


def _merge_bars(old: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame | None:
    """Merge freshly downloaded bars into cached history. Returns None => cache unusable for this ticker."""
    if (old.index.tz is None) != (new.index.tz is None):
        return None
    if new.index.tz is not None:
        new = new.copy()
        new.index = new.index.tz_convert(old.index.tz)
    ov = old.index.intersection(new.index)
    if len(ov):
        a = old.loc[ov, "Close"].to_numpy(dtype=float)
        b = new.loc[ov, "Close"].to_numpy(dtype=float)
        ok = np.isfinite(a) & np.isfinite(b) & (a > 0)
        if ok.any() and float(np.max(np.abs(b[ok] / a[ok] - 1.0))) > ADJ_TOLERANCE:
            return None  # price history was re-based (split / bonus) => cached bars are stale
    comb = pd.concat([old, new])
    comb = comb[~comb.index.duplicated(keep="last")].sort_index()  # fresh bar wins over cached bar
    return comb


def fetch_interval_cached(
    tickers: list[str], interval: str, period: str, min_bars: int = 20
) -> dict[str, pd.DataFrame]:
    """
    Same result as fetch_interval_batched(), but re-uses previously downloaded bars:
      1. load cached history from data_cache/
      2. download only bars since (oldest cached bar of the cohort - overlap)  -> a few KB instead of MBs
      3. merge (fresh wins), trim to `period`, save the cache
    Falls back to a full download for: new tickers, stale tickers, split/bonus-adjusted tickers,
    a changed PERIOD, an unreadable cache, FULL_REFRESH=1 or a cache older than FULL_REFRESH_DAYS.
    """
    cfg = _INTERVAL_CFG.get(interval)
    if not INCREMENTAL_FETCH or cfg is None or not tickers:
        return fetch_interval_batched(tickers, interval, period, min_bars=min_bars)

    t0 = time.time()
    now = pd.Timestamp.now(tz="UTC")
    cache, meta = _load_cache(interval, period)

    force_full = FULL_REFRESH
    if not force_full and cache:
        try:
            age = (now - _utc(meta.get("full_at"))).total_seconds() / 86400
            force_full = age > FULL_REFRESH_DAYS
        except Exception:
            force_full = True
    usable = {} if force_full else {t: df for t, df in cache.items() if t in set(tickers) and len(df)}

    full_list = [t for t in tickers if t not in usable]
    n_new = len(full_list)
    stale: list[str] = []
    fresh: list[str] = []
    delta_start: str | None = None
    if usable:
        last_utc = {t: _utc(df.index[-1]) for t, df in usable.items()}
        cohort_last = max(last_utc.values())
        gap = pd.Timedelta(days=cfg["cohort_gap_days"])
        stale = [t for t, ts in last_utc.items() if cohort_last - ts > gap]
        fresh = [t for t in usable if t not in stale]
        if fresh:
            start_ts = min(last_utc[t] for t in fresh) - pd.Timedelta(days=cfg["overlap_days"])
            if cfg["limit_days"] and (now - start_ts).days > cfg["limit_days"]:
                stale += fresh  # cache older than Yahoo's look-back for this interval
                fresh = []
            else:
                delta_start = start_ts.strftime("%Y-%m-%d")
        full_list += stale

    merged: dict[str, pd.DataFrame] = {}
    n_added = 0
    redo: list[str] = []
    cache_fallback = False
    tail_mode = ""

    # Fast path for 30-min scans: fetch ONLY the latest closed tail candle(s) and combine with cache!
    if fresh and delta_start:
        now_ist_dt = now.to_pydatetime().astimezone(IST)
        min_age_days = (now - min(last_utc[t] for t in fresh)).total_seconds() / 86400.0
        if FAST_INTRADAY_TAIL and RUN_MODE == "scan" and interval == "1d" and min_age_days <= 4.0 and (now_ist_dt.hour, now_ist_dt.minute) < (15, 35):
            # 1D bar cannot be closed mid-session — reuse cached daily bars with ZERO Yahoo download!
            merged = dict(usable)
            tail_mode = "cache_reuse_midday"
            log.info("[1d] mid-session scan — reused %d cached tickers (0 bytes fetched from Yahoo)", len(merged))
        else:
            if FAST_INTRADAY_TAIL and RUN_MODE == "scan" and interval == "30m" and min_age_days <= 1.6:
                delta = fetch_interval_batched(fresh, interval, "1d", min_bars=1, start=None)
                tail_mode = "tail_1d"
            elif FAST_INTRADAY_TAIL and RUN_MODE == "scan" and interval == "1h" and min_age_days <= 1.6:
                delta = fetch_interval_batched(fresh, interval, "2d", min_bars=1, start=None)
                tail_mode = "tail_2d"
            else:
                delta = fetch_interval_batched(fresh, interval, period, min_bars=1, start=delta_start)
                tail_mode = f"delta_{delta_start}"
            if not delta:
                cache_fallback = True
                log.warning("[%s] incremental download returned no bars (market closed or Yahoo issue) - using cache", interval)
            for t in fresh:
                old, new = usable[t], delta.get(t)
                if new is None or new.empty:
                    merged[t] = old
                    continue
                comb = _merge_bars(old, new)
                if comb is None:
                    redo.append(t)
                    continue
                n_added += max(0, len(comb) - len(old))
                merged[t] = comb
            full_list += redo

    full: dict[str, pd.DataFrame] = {}
    if full_list:
        full = fetch_interval_batched(full_list, interval, period, min_bars=min_bars)

    allf = {**merged, **full}
    keep_days = _period_days(period)
    trimmed: dict[str, pd.DataFrame] = {}
    for t, df in allf.items():
        cutoff = df.index[-1] - pd.Timedelta(days=keep_days)
        trimmed[t] = df[df.index >= cutoff]

    full_at = now.isoformat() if (not usable) else str(meta.get("full_at") or now.isoformat())
    _save_cache(interval, period, trimmed, full_at)

    elapsed_i = round(time.time() - t0, 1)
    mode_lbl = "full" if force_full else (tail_mode or ("delta" if delta_start else "cold"))
    fstat = _HEALTH["fetch"].setdefault(interval, {})
    fstat.update({
        "mode": mode_lbl,
        "delta_start": delta_start or "",
        "reused": len(merged),
        "new_bars": n_added,
        "new_tickers": n_new,
        "stale_refetched": len(stale) + len(redo),
        "missing": len(tickers) - len([t for t in tickers if t in trimmed and len(trimmed[t]) >= min_bars]),
        "cache_fallback": cache_fallback,
        "elapsed_s": elapsed_i,
        "full_at": full_at[:16].replace("T", " "),
    })

    log.info(
        "[%s] cache: %d reused (+%d new bars) | %d new tickers | %d stale/adjusted refetched | %s | %.1fs",
        interval, len(merged), n_added, n_new, len(stale) + len(redo),
        "FULL refresh" if force_full else (f"delta from {delta_start}" if delta_start else "cold start (no cache)"),
        elapsed_i,
    )
    return {t: df for t, df in trimmed.items() if t in set(tickers) and len(df) >= min_bars}


def resample_nse_intraday(df_1h: pd.DataFrame, hours: int) -> pd.DataFrame:
    """
    Resample 1h NSE bars into session-aligned 2h or 4h candles anchored at 09:15 IST.
      - 2h: [09:15-11:15), [11:15-13:15), [13:15-15:30] (merges final 15m bar cleanly)
      - 4h: [09:15-13:15), [13:15-15:30]
    """
    if df_1h.empty:
        return df_1h
    ist_idx = _to_ist_index(df_1h.index)
    work = df_1h.copy()
    work.index = ist_idx
    mins_from_open = (ist_idx.hour * 60 + ist_idx.minute) - (9 * 60 + 15)
    if hours == 2:
        bucket = np.where(mins_from_open < 120, 0, np.where(mins_from_open < 240, 1, 2))
    else:
        bucket = np.where(mins_from_open < 240, 0, 1)

    work["_date"] = ist_idx.date
    work["_bucket"] = bucket
    work["_ts"] = ist_idx
    agg = (
        work.groupby(["_date", "_bucket"], sort=True)
        .agg(
            _ts=("_ts", "first"),
            Open=("Open", "first"),
            High=("High", "max"),
            Low=("Low", "min"),
            Close=("Close", "last"),
            Volume=("Volume", "sum"),
        )
        .dropna(subset=["Close"])
    )
    agg.index = pd.DatetimeIndex(agg["_ts"])
    return agg[["Open", "High", "Low", "Close", "Volume"]]


def resample_calendar(df_1d: pd.DataFrame, freq: str) -> pd.DataFrame:
    """Resample daily OHLCV to weekly ('W-FRI') or monthly ('ME'/'M')."""
    if df_1d.empty:
        return df_1d
    agg_map = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    try:
        out = df_1d.resample(freq).agg(agg_map)
    except ValueError:
        fallback = "M" if freq == "ME" else freq
        out = df_1d.resample(fallback).agg(agg_map)
    return out.dropna(subset=["Close"])


# ----------------------------------------------------------------------------
# 3. Pine-Compatible Indicator & State Engine (Exact port of original main.py)
# ----------------------------------------------------------------------------
def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n).mean()


def rma(s: pd.Series, n: int) -> pd.Series:
    """Pine ta.rma: SMA-seeded Wilder smoothing."""
    v = s.to_numpy(dtype=float)
    out = np.full(len(v), np.nan)
    valid = np.flatnonzero(~np.isnan(v))
    if len(valid) < n:
        return pd.Series(out, index=s.index)
    i0 = valid[0] + n - 1
    out[i0] = np.nanmean(v[valid[0]: i0 + 1])
    a = 1.0 / n
    for i in range(i0 + 1, len(v)):
        x = v[i]
        out[i] = out[i - 1] if np.isnan(x) else a * x + (1 - a) * out[i - 1]
    return pd.Series(out, index=s.index)


def true_range(df: pd.DataFrame, handle_na: bool) -> pd.Series:
    pc = df["Close"].shift(1)
    tr = pd.concat(
        [df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()],
        axis=1,
    ).max(axis=1, skipna=True)
    if not handle_na and len(tr) > 0:
        tr.iloc[0] = np.nan
    return tr


def pine_rsi(close: pd.Series, n: int = 14) -> pd.Series:
    ch = close.diff()
    up, down = rma(ch.clip(lower=0), n), rma((-ch).clip(lower=0), n)
    rsi = 100 - 100 / (1 + up / down)
    rsi = rsi.where(down != 0, 100.0).where(up != 0, 0.0).where(up.notna() & down.notna())
    return rsi


def pine_dmi(df: pd.DataFrame, n: int, adx_smooth: int):
    up = df["High"].diff()
    down = -df["Low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index).where(up.notna())
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index).where(down.notna())
    trur = rma(true_range(df, handle_na=False), n)
    plus = (100 * rma(plus_dm, n) / trur).ffill()
    minus = (100 * rma(minus_dm, n) / trur).ffill()
    total = plus + minus
    adx = 100 * rma((plus - minus).abs() / total.where(total != 0, 1.0), adx_smooth)
    return plus, minus, adx


def pine_supertrend(df: pd.DataFrame, factor: float, atr_period: int) -> pd.Series:
    """Returns direction series like Pine: -1 = bullish (BUY), +1 = bearish (SELL)."""
    atr = rma(true_range(df, handle_na=True), atr_period).to_numpy()
    hl2 = ((df["High"] + df["Low"]) / 2).to_numpy()
    close = df["Close"].to_numpy()
    n = len(df)
    ub_f = np.full(n, np.nan)
    lb_f = np.full(n, np.nan)
    st = np.full(n, np.nan)
    direction = np.ones(n)
    for i in range(n):
        ub = hl2[i] + factor * atr[i]
        lb = hl2[i] - factor * atr[i]
        prev_lb = 0.0 if i == 0 or np.isnan(lb_f[i - 1]) else lb_f[i - 1]
        prev_ub = 0.0 if i == 0 or np.isnan(ub_f[i - 1]) else ub_f[i - 1]
        prev_close = close[i - 1] if i > 0 else np.nan
        lb_f[i] = lb if (lb > prev_lb or prev_close < prev_lb) else prev_lb
        ub_f[i] = ub if (ub < prev_ub or prev_close > prev_ub) else prev_ub
        if i == 0 or np.isnan(atr[i - 1]):
            direction[i] = 1
        elif st[i - 1] == prev_ub:
            direction[i] = -1 if close[i] > ub_f[i] else 1
        else:
            direction[i] = 1 if close[i] < lb_f[i] else -1
        st[i] = lb_f[i] if direction[i] == -1 else ub_f[i]
    return pd.Series(direction, index=df.index)


STATE_ORDER = [
    "CROSS_BUY", "EXPAND_BUY", "EARLY_BUY", "WEAK_BUY",
    "CROSS_SELL", "EXPAND_SELL", "EARLY_SELL", "WEAK_SELL",
]

SHORT_STATE = {
    "EARLY_BUY": "BUY [EARLY]",
    "CROSS_BUY": "BUY [CROSS]",
    "EXPAND_BUY": "BUY [EXPANDING]",
    "WEAK_BUY": "NONE [BULL WEAKENING]",
    "EARLY_SELL": "SELL [EARLY]",
    "CROSS_SELL": "SELL [CROSS]",
    "EXPAND_SELL": "SELL [EXPANDING]",
    "WEAK_SELL": "NONE [BEAR WEAKENING]",
    "NONE": "NONE",
}

STATE_REASON = {
    "CROSS_BUY": "Bullish crossover with rising value",
    "EXPAND_BUY": "Above signal, rising and gap expanding",
    "EARLY_BUY": "Below signal, rising and converging",
    "WEAK_BUY": "Above signal but bullish movement weakening",
    "CROSS_SELL": "Bearish crossunder with falling value",
    "EXPAND_SELL": "Below signal, falling and gap expanding",
    "EARLY_SELL": "Above signal, falling and converging",
    "WEAK_SELL": "Below signal but bearish movement weakening",
    "NONE": "No clear shift",
}

# Compact legend indices for embedded JSON
IND_NAMES = ["Momentum", "ROC", "MACD", "TSI", "RSI", "Supertrend", "EMA50/200", "ADX"]
IND_STATES = [
    "NONE", "CROSS_BUY", "EXPAND_BUY", "EARLY_BUY", "WEAK_BUY",
    "CROSS_SELL", "EXPAND_SELL", "EARLY_SELL", "WEAK_SELL", "BUY", "SELL",
]
IND_STATE_IDX = {k: i for i, k in enumerate(IND_STATES)}
IND_LABELS = [
    SHORT_STATE.get(k, k) for k in IND_STATES
]
IND_REASONS = [
    STATE_REASON.get(k, "") for k in IND_STATES
]


def indicator_state(v: pd.Series, s: pd.Series) -> pd.Series:
    vp, sp = v.shift(1), s.shift(1)
    rising, falling = v > vp, v < vp
    gap_now, gap_prev = (v - s).abs(), (vp - sp).abs()
    shrinking, expanding = gap_now < gap_prev, gap_now > gap_prev
    bull_cross = (v > s) & (vp <= sp)
    bear_cross = (v < s) & (vp >= sp)

    early_buy = (v < s) & rising & shrinking & ((v - vp) > (s - sp))
    cross_buy = bull_cross & rising
    expand_buy = (v > s) & rising & expanding
    weak_buy = (v > s) & ~expand_buy & (shrinking | falling)
    early_sell = (v > s) & falling & shrinking & ((vp - v) > (sp - s))
    cross_sell = bear_cross & falling
    expand_sell = (v < s) & falling & expanding
    weak_sell = (v < s) & ~expand_sell & (shrinking | rising)

    conds = [
        cross_buy, expand_buy, early_buy, weak_buy,
        cross_sell, expand_sell, early_sell, weak_sell,
    ]
    return pd.Series(np.select(conds, STATE_ORDER, default="NONE"), index=v.index)


def buy_pts(state: pd.Series) -> pd.Series:
    ok = ["CROSS_BUY", "EXPAND_BUY"] + (["EARLY_BUY"] if INCLUDE_EARLY_BUY else [])
    return state.isin(ok).astype(float)


def sell_pts(state: pd.Series) -> pd.Series:
    ok = ["CROSS_SELL", "EXPAND_SELL"] + (["EARLY_SELL"] if INCLUDE_EARLY_SELL else [])
    return state.isin(ok).astype(float)


def compute_signals(df: pd.DataFrame) -> pd.DataFrame:
    """Compute Pine-compatible indicator states, scores, and BUY/SELL transitions."""
    c = df["Close"]
    out = pd.DataFrame(index=df.index)
    out["Close"] = c
    out["Low"] = df["Low"]

    # Momentum 10 / SMA 10
    mom = c.diff(10)
    states = {"Momentum": indicator_state(mom, sma(mom, 10))}
    # ROC 9 / SMA 10
    roc = 100 * (c - c.shift(9)) / c.shift(9).replace(0, np.nan)
    states["ROC"] = indicator_state(roc, sma(roc, 10))
    # MACD 12/26/9
    macd = ema(c, 12) - ema(c, 26)
    macd_sig = ema(macd, 9)
    states["MACD"] = indicator_state(macd, macd_sig)
    out["MACD_hist"] = macd - macd_sig
    # TSI 25/13, signal 13
    pc = c.diff()
    num = ema(ema(pc, 25), 13)
    den = ema(ema(pc.abs(), 25), 13)
    tsi = pd.Series(np.where(den.fillna(0) != 0, 100 * num / den, 0.0), index=c.index)
    states["TSI"] = indicator_state(tsi, ema(tsi, 13))
    # RSI 14 / EMA 14
    rsi = pine_rsi(c, 14)
    states["RSI"] = indicator_state(rsi, ema(rsi, 14))
    out["RSI"] = rsi

    for k, v in states.items():
        out[f"{k}_state"] = v

    # Supertrend / EMA alignment / ADX
    st_dir = pine_supertrend(df, ST_FACTOR, ST_ATR_PERIOD)
    st_buy, st_sell = st_dir < 0, st_dir > 0
    ema_f, ema_s = ema(c, EMA_FAST), ema(c, EMA_SLOW)
    ema_buy = (c > ema_f) & (ema_f > ema_s)
    ema_sell = (c < ema_f) & (ema_f < ema_s)
    di_p, di_m, adx = pine_dmi(df, ADX_LEN, ADX_LEN)
    adx_buy = (adx >= ADX_MIN) & (di_p > di_m)
    adx_sell = (adx >= ADX_MIN) & (di_m > di_p)

    out["Supertrend_state"] = np.where(st_buy, "BUY", np.where(st_sell, "SELL", "NONE"))
    out["EMA_state"] = np.where(ema_buy, "BUY", np.where(ema_sell, "SELL", "NONE"))
    out["ADX_state"] = np.where(adx_buy, "BUY", np.where(adx_sell, "SELL", "NONE"))
    out["ADX"] = adx
    out["ATR"] = rma(true_range(df, handle_na=True), 14)
    out["ST_dir"] = st_dir

    base_buy = sum(buy_pts(s) for s in states.values())
    base_sell = sum(sell_pts(s) for s in states.values())
    raw_buy = base_buy + st_buy.astype(float) + ema_buy.astype(float) + adx_buy.astype(float)
    raw_sell = base_sell + st_sell.astype(float) + ema_sell.astype(float) + adx_sell.astype(float)
    buy_score = raw_buy.clip(upper=SCORE_CAP)
    sell_score = raw_sell.clip(upper=SCORE_CAP)

    is_buy = (buy_score >= MIN_BUY_SCORE) & (buy_score > sell_score)
    is_sell = (sell_score >= MIN_SELL_SCORE) & (sell_score > buy_score)
    new_buy = is_buy & ~is_buy.shift(1, fill_value=False)
    new_sell = is_sell & ~is_sell.shift(1, fill_value=False)

    pos = pd.Series(np.arange(len(df)), index=df.index)
    last_sig_pos = pos.where(new_buy | new_sell).ffill()

    out["buy_score"], out["sell_score"] = buy_score, sell_score
    out["signal"] = np.where(is_buy, "BUY", np.where(is_sell, "SELL", "NONE"))
    out["new_signal"] = np.where(new_buy, "BUY", np.where(new_sell, "SELL", ""))
    out["bars_since"] = pos - last_sig_pos
    return out


# ----------------------------------------------------------------------------
# 4. Compact Summaries & 6-Month Backtest Engine
# ----------------------------------------------------------------------------
def _sig_code(s: str) -> str:
    return "B" if s == "BUY" else "S" if s == "SELL" else "N"


def _fmt_ts(ts: pd.Timestamp, tf_id: str) -> str:
    if tf_id in {"1D", "1W", "1M"}:
        return ts.strftime("%Y-%m-%d")
    if ts.tzinfo is not None:
        return ts.tz_convert(IST).strftime("%Y-%m-%d %H:%M")
    return ts.strftime("%Y-%m-%d %H:%M")


def compact_tf_summary(sig: pd.DataFrame, tf_id: str) -> dict[str, Any]:
    """Build compact per-timeframe snapshot including historical lookback signals."""
    last, prev = sig.iloc[-1], sig.iloc[-2]
    n_lookback = len(TF_MAP[tf_id]["lookbacks"])
    hist = []
    for k in range(n_lookback):
        pos = -1 - k
        if abs(pos) <= len(sig):
            row = sig.iloc[pos]
            hist.append([
                _sig_code(str(row["signal"])),
                int(round(float(row["buy_score"]))),
                int(round(float(row["sell_score"]))),
                _fmt_ts(sig.index[pos], tf_id),
            ])
        else:
            hist.append(["", 0, 0, ""])

    state_indices = [
        IND_STATE_IDX.get(str(last["Momentum_state"]), 0),
        IND_STATE_IDX.get(str(last["ROC_state"]), 0),
        IND_STATE_IDX.get(str(last["MACD_state"]), 0),
        IND_STATE_IDX.get(str(last["TSI_state"]), 0),
        IND_STATE_IDX.get(str(last["RSI_state"]), 0),
        IND_STATE_IDX.get(str(last["Supertrend_state"]), 0),
        IND_STATE_IDX.get(str(last["EMA_state"]), 0),
        IND_STATE_IDX.get(str(last["ADX_state"]), 0),
    ]
    prev_c = float(prev["Close"])
    last_c = float(last["Close"])
    chg = ((last_c / prev_c) - 1.0) * 100.0 if prev_c > 0 else 0.0

    return {
        "s": _sig_code(str(last["signal"])),
        "ns": _sig_code(str(last["new_signal"])) if last["new_signal"] else "",
        "bs": int(round(float(last["buy_score"]))),
        "ss": int(round(float(last["sell_score"]))),
        "bc": None if pd.isna(last["bars_since"]) else int(last["bars_since"]),
        "c": round(last_c, 2),
        "p": round(chg, 2),
        "ts": _fmt_ts(sig.index[-1], tf_id),
        "h": hist,
        "i": state_indices,
        "rsi": _safe_float(last["RSI"], 1),
        "adx": _safe_float(last["ADX"], 1),
    }


def _row_ind_indices(row: Any) -> list[int]:
    """Return compact 8-element list of IND_STATES indices for a signal DataFrame row."""
    return [
        IND_STATE_IDX.get(str(row["Momentum_state"]), 0),
        IND_STATE_IDX.get(str(row["ROC_state"]), 0),
        IND_STATE_IDX.get(str(row["MACD_state"]), 0),
        IND_STATE_IDX.get(str(row["TSI_state"]), 0),
        IND_STATE_IDX.get(str(row["RSI_state"]), 0),
        IND_STATE_IDX.get(str(row["Supertrend_state"]), 0),
        IND_STATE_IDX.get(str(row["EMA_state"]), 0),
        IND_STATE_IDX.get(str(row["ADX_state"]), 0),
    ]


def backtest_signals(
    sig: pd.DataFrame, tf_id: str, months: int = BACKTEST_MONTHS
) -> tuple[list[Any], list[list[Any]]]:
    """
    Simulate fixed-allocation long-only virtual portfolio over the last `months` months:
      - Enters on NEW BUY transition at bar close (when flat).
      - Exits on NEW SELL transition at bar close (when long).
      - Any still-open trade at the end of the window is marked-to-market at the last close.

    Returns:
      (summary, trades)
      - summary: [trades, wins, gross_profit_pct, gross_loss_pct, max_dd_pct, net_pct, open_flag, avg_bars]
      - trades: list of compact trade records:
          [in_ts, out_ts, in_p, out_p, in_bs, in_ss, out_bs, out_ss, bars, open_flag,
           in_inds, out_inds, in_rsi, out_rsi, in_adx, out_adx]
    """
    empty_summary = [0, 0, 0.0, 0.0, 0.0, 0.0, 0, 0.0]
    if sig.empty:
        return empty_summary, []

    # For 30m Yahoo Finance returns at most 60d; use all available bars
    if tf_id == "30m":
        window = sig
    else:
        cutoff = sig.index[-1] - pd.DateOffset(months=months)
        window = sig[sig.index >= cutoff]

    if len(window) < 2:
        return empty_summary, []

    closes = window["Close"].to_numpy(dtype=float)
    lows = window["Low"].to_numpy(dtype=float) if "Low" in window.columns else closes
    new_sigs = window["new_signal"].to_numpy()
    buy_scores = window["buy_score"].to_numpy(dtype=float)
    sell_scores = window["sell_score"].to_numpy(dtype=float)
    rsis = window["RSI"].to_numpy(dtype=float)
    adxs = window["ADX"].to_numpy(dtype=float)
    idxs = window.index

    in_pos = False
    entry_price = 0.0
    peak_price = 0.0
    entry_bar = 0
    cooldown_until = -1
    entry_ts = ""
    entry_bs = 0
    entry_ss = 0
    entry_inds: list[int] = []
    entry_rsi: float | None = None
    entry_adx: float | None = None

    rets: list[float] = []
    bars_held: list[int] = []
    trades: list[list[Any]] = []

    def _round_opt(v: float, d: int = 1) -> float | None:
        return None if (v is None or math.isnan(v) or math.isinf(v)) else round(float(v), d)

    def _close_trade(i_bar: int, exit_px: float, reason: str, is_open: int) -> None:
        row_x = window.iloc[i_bar]
        held_b = i_bar - entry_bar
        out_bs = int(round(buy_scores[i_bar])) if not math.isnan(buy_scores[i_bar]) else 0
        out_ss = int(round(sell_scores[i_bar])) if not math.isnan(sell_scores[i_bar]) else 0
        gross_ret = (exit_px - entry_price) / entry_price
        cost_dec = (COST_PCT / 100.0) if (not is_open and COST_PCT > 0) else 0.0
        rets.append(gross_ret - cost_dec)
        bars_held.append(held_b)
        trades.append([
            entry_ts,
            _fmt_ts(idxs[i_bar], tf_id),
            round(entry_price, 2),
            round(float(exit_px), 2),
            entry_bs,
            entry_ss,
            out_bs,
            out_ss,
            held_b,
            is_open,
            entry_inds,
            _row_ind_indices(row_x),
            entry_rsi,
            _round_opt(rsis[i_bar], 1),
            entry_adx,
            _round_opt(adxs[i_bar], 1),
            reason,  # index 16: "SELL" | "SL" | "TSL" | "M2M"
        ])

    for i in range(len(window)):
        ns = new_sigs[i]
        price = closes[i]
        low_px = lows[i] if not math.isnan(lows[i]) else price
        if math.isnan(price) or price <= 0:
            continue
        if not in_pos:
            if ns == "BUY" and i >= cooldown_until:
                row = window.iloc[i]
                in_pos = True
                entry_price = price
                peak_price = price
                entry_bar = i
                entry_ts = _fmt_ts(idxs[i], tf_id)
                entry_bs = int(round(buy_scores[i])) if not math.isnan(buy_scores[i]) else 0
                entry_ss = int(round(sell_scores[i])) if not math.isnan(sell_scores[i]) else 0
                entry_inds = _row_ind_indices(row)
                entry_rsi = _round_opt(rsis[i], 1)
                entry_adx = _round_opt(adxs[i], 1)
        else:
            if price > peak_price:
                peak_price = price
            held = i - entry_bar
            probe_px = low_px if SL_INTRABAR else price

            hit_sl = SL_PCT > 0 and probe_px <= entry_price * (1.0 - SL_PCT / 100.0)
            hit_tsl = TRAILING_SL_PCT > 0 and probe_px <= peak_price * (1.0 - TRAILING_SL_PCT / 100.0)
            atr_val = float(window["ATR"].iloc[i]) if "ATR" in window.columns and pd.notna(window["ATR"].iloc[i]) else 0.0
            hit_atr = SL_ATR_MULT > 0 and atr_val > 0 and probe_px <= (peak_price - SL_ATR_MULT * atr_val)
            st_flip = SL_USE_SUPERTREND and "ST_dir" in window.columns and float(window["ST_dir"].iloc[i]) > 0
            hit_sig = ns == "SELL" and held >= MIN_HOLD_BARS

            if hit_sl:
                stop_px = entry_price * (1.0 - SL_PCT / 100.0) if SL_INTRABAR else price
                _close_trade(i, min(stop_px, price) if SL_INTRABAR else price, "SL", 0)
                cooldown_until = i + COOLDOWN_BARS + 1 if COOLDOWN_BARS > 0 else -1
                in_pos = False
            elif hit_tsl:
                tstop_px = peak_price * (1.0 - TRAILING_SL_PCT / 100.0) if SL_INTRABAR else price
                _close_trade(i, min(tstop_px, price) if SL_INTRABAR else price, "TSL", 0)
                cooldown_until = i + COOLDOWN_BARS + 1 if COOLDOWN_BARS > 0 else -1
                in_pos = False
            elif hit_atr:
                astop_px = peak_price - SL_ATR_MULT * atr_val if SL_INTRABAR else price
                _close_trade(i, min(astop_px, price) if SL_INTRABAR else price, "ATR_SL", 0)
                cooldown_until = i + COOLDOWN_BARS + 1 if COOLDOWN_BARS > 0 else -1
                in_pos = False
            elif st_flip:
                _close_trade(i, price, "ST_SL", 0)
                cooldown_until = i + COOLDOWN_BARS + 1 if COOLDOWN_BARS > 0 else -1
                in_pos = False
            elif hit_sig:
                _close_trade(i, price, "SELL", 0)
                in_pos = False

    open_flag = 0
    if in_pos and not math.isnan(closes[-1]) and entry_price > 0:
        open_flag = 1
        _close_trade(len(window) - 1, float(closes[-1]), "M2M", 1)
    n = len(rets)
    if n == 0:
        return empty_summary, []

    wins = sum(1 for r in rets if r > 0)
    gp = sum(r for r in rets if r > 0) * 100.0
    gl = sum(-r for r in rets if r < 0) * 100.0
    net = sum(rets) * 100.0

    # Equity curve starting at 1.0 * allocation (fixed allocation per signal)
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in rets:
        eq += r
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = (peak - eq) / peak * 100.0
            if dd > max_dd:
                max_dd = dd
    max_dd = min(max_dd, 100.0)
    avg_bars = sum(bars_held) / n

    return [
        n,
        wins,
        round(gp, 2),
        round(gl, 2),
        round(max_dd, 2),
        round(net, 2),
        open_flag,
        round(avg_bars, 1),
    ], trades


def write_bt_trade_files(bt_trades_all: dict[str, dict[str, list[list[Any]]]]) -> tuple[int, float]:
    """Write one compact JSON file per ticker under BT_TRADES_DIR for lazy-loading."""
    BT_TRADES_DIR.mkdir(parents=True, exist_ok=True)
    expected = set()
    total_bytes = 0
    for ticker, tf_map in sorted(bt_trades_all.items()):
        fname = f"{ticker}.json"
        expected.add(fname)
        out_path = BT_TRADES_DIR / fname
        raw = json.dumps(tf_map, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
        out_path.write_text(raw, encoding="utf-8")
        total_bytes += len(raw.encode("utf-8"))

    # Remove stale files for tickers no longer in the scan
    for old_file in BT_TRADES_DIR.glob("*.json"):
        if old_file.name not in expected:
            try:
                old_file.unlink()
            except OSError:
                pass
    return len(expected), total_bytes / (1024 * 1024)


def write_bt_summary(backtest_map: dict[str, dict[str, list[Any]]], health: dict[str, Any] | None = None) -> float:
    """Write compact backtest summary (all tickers x timeframes) used by the dashboard."""
    now_ist = datetime.now(timezone.utc).astimezone(IST)
    doc: dict[str, Any] = {
        "updated_ist": now_ist.strftime("%Y-%m-%d %H:%M"),
        "months": BACKTEST_MONTHS,
        "cost_pct": COST_PCT,
        "sl_pct": SL_PCT,
        "trailing_sl_pct": TRAILING_SL_PCT,
        "sl_atr_mult": SL_ATR_MULT,
        "sl_use_supertrend": SL_USE_SUPERTREND,
        "min_hold_bars": MIN_HOLD_BARS,
        "cooldown_bars": COOLDOWN_BARS,
        "backtest": backtest_map,
    }
    if health is not None:
        doc["health"] = health
    raw = json.dumps(doc, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    BT_SUMMARY_FILE.write_text(raw, encoding="utf-8")
    return len(raw.encode("utf-8")) / 1024


def load_bt_summary() -> dict[str, Any]:
    try:
        return json.loads(BT_SUMMARY_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load_bt_trade_files() -> dict[str, Any]:
    """Read bt_trades/*.json back (only needed when EMBED_BT_TRADES=1 in scan mode)."""
    out: dict[str, Any] = {}
    if BT_TRADES_DIR.exists():
        for fp in BT_TRADES_DIR.glob("*.json"):
            try:
                out[fp.stem] = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
    return out


def summarize_for_telegram(ticker: str, sig: pd.DataFrame) -> dict[str, Any]:
    """Verbose summary for the configured alert timeframe (Telegram notifications)."""
    last, prev = sig.iloc[-1], sig.iloc[-2]
    ind_cols = ["Momentum", "ROC", "MACD", "TSI", "RSI"]
    inds: list[dict[str, str]] = []
    for name in ind_cols:
        st = str(last[f"{name}_state"])
        reason = STATE_REASON[st]
        if name == "MACD" and st == "EXPAND_BUY" and last["MACD_hist"] > prev["MACD_hist"]:
            reason = "Above signal with expanding positive histogram"
        if name == "MACD" and st == "EXPAND_SELL" and last["MACD_hist"] < prev["MACD_hist"]:
            reason = "Below signal with expanding negative histogram"
        inds.append({"name": name, "label": SHORT_STATE[st], "reason": reason})
    inds.append({"name": "Supertrend", "label": str(last["Supertrend_state"]), "reason": ""})
    inds.append({"name": "EMA50/200", "label": str(last["EMA_state"]), "reason": ""})
    adx_val = float(last["ADX"]) if pd.notna(last["ADX"]) else float("nan")
    adx_txt = f"{last['ADX_state']} ({adx_val:.1f})" if not math.isnan(adx_val) else f"{last['ADX_state']} (N/A)"
    inds.append({"name": "ADX", "label": adx_txt, "reason": ""})
    return {
        "ticker": ticker,
        "bar_ts": str(sig.index[-1]),
        "close": float(last["Close"]),
        "change_pct": float((last["Close"] / prev["Close"] - 1) * 100),
        "signal": str(last["signal"]),
        "new_signal": str(last["new_signal"]),
        "buy_score": float(last["buy_score"]),
        "sell_score": float(last["sell_score"]),
        "inds": inds,
    }


# ----------------------------------------------------------------------------
# 5. Telegram (de-duplicated per ticker/signal/bar)
# ----------------------------------------------------------------------------
def load_state() -> dict[str, str]:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict[str, str]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def send_telegram(text: str) -> bool:
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        log.warning("Telegram credentials missing - skipping notification")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(text), 4000):
        try:
            r = requests.post(
                url,
                data={"chat_id": TELEGRAM_CHAT_ID, "text": text[i: i + 4000], "parse_mode": "HTML"},
                timeout=15,
            )
            r.raise_for_status()
        except requests.RequestException as exc:
            log.error("Telegram send failed: %s", exc)
            return False
    return True


def notify(results: list[dict[str, Any]], screener_rows: list[dict[str, Any]] | None = None, bt_map: dict[str, Any] | None = None) -> None:
    if not results:
        return
    state = load_state()
    watchlist = load_watchlist() if ALERT_RULE == "watchlist" else set()
    scr_by_tk = {r["t"]: r for r in (screener_rows or [])}
    bt_source = bt_map or load_bt_summary().get("backtest", {})

    def _passes_rule(tk: str, sig: str) -> str | None:
        if ALERT_RULE == "watchlist":
            return "Watchlist" if tk in watchlist else None
        if ALERT_RULE == "confluence":
            row = scr_by_tk.get(tk, {})
            tfs = row.get("tf", {})
            target = "B" if sig == "BUY" else "S"
            aligned = sum(1 for v in tfs.values() if isinstance(v, dict) and v.get("s") == target)
            return f"Confluence {aligned}/{len(tfs)}" if aligned >= ALERT_MIN_CONFLUENCE else None
        if ALERT_RULE == "best_tf":
            m = bt_source.get(tk, {})
            best_tf, best_net = None, -1e9
            for tf_id, arr in m.items():
                if isinstance(arr, list) and len(arr) >= 6 and arr[0] > 0 and arr[5] > best_net:
                    best_tf, best_net = tf_id, arr[5]
            return f"Best TF ({best_tf}, {best_net:+.1f}%)" if best_tf == ALERT_TIMEFRAME else None
        return ""

    blocks: list[str] = []
    sent_keys: dict[str, str] = {}
    for r in results:
        sig = r["new_signal"]
        if not sig:
            continue
        reason_tag = _passes_rule(r["ticker"], sig)
        if reason_tag is None:
            continue
        key = f"{r['ticker']}|{ALERT_TIMEFRAME}|{sig}"
        if state.get(key) == r["bar_ts"]:
            continue
        icon = "🟢" if sig == "BUY" else "🔴"
        detail = ", ".join(f"{i['name']}: {i['label']}" for i in r["inds"])
        rule_line = f" | {html.escape(reason_tag)}" if reason_tag else ""
        blocks.append(
            f"{icon} <b>{html.escape(r['ticker'])}</b> [{ALERT_TIMEFRAME}] {sig} @ {r['close']:.2f}{rule_line}\n"
            f"Score BUY {r['buy_score']:.0f} | SELL {r['sell_score']:.0f} ({html.escape(r['bar_ts'])})\n"
            f"<i>{html.escape(detail)}</i>"
        )
        sent_keys[key] = r["bar_ts"]
    if not blocks:
        log.info("No new %s BUY/SELL signals matching ALERT_RULE=%s for Telegram", ALERT_TIMEFRAME, ALERT_RULE)
        return
    if send_telegram(f"📈 <b>Signal alerts ({ALERT_TIMEFRAME} · {ALERT_RULE})</b>\n\n" + "\n\n".join(blocks)):
        state.update(sent_keys)
        save_state(state)


def finalize_health(
    tickers: list[str],
    tf_frames: dict[str, dict[str, pd.DataFrame]],
    failed: list[str],
    elapsed_s: float,
) -> dict[str, Any]:
    """Compute per-TF coverage, stale-ticker lists, and actionable error/warning records."""
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    market_open = _is_nse_market_open(now_ist)
    total = len(tickers)

    _HEALTH["elapsed_s"] = round(elapsed_s, 1)
    _HEALTH["market_open"] = market_open
    _HEALTH["checked_ist"] = now_ist.strftime("%Y-%m-%d %H:%M")
    _HEALTH["run_mode"] = RUN_MODE

    # Interval-level fetch issues
    for iv, st in _HEALTH["fetch"].items():
        cf = int(st.get("chunks_failed") or 0)
        ct = int(st.get("chunks_total") or 0)
        if cf > 0:
            _add_issue(
                "error",
                f"FETCH_CHUNK_{iv.upper()}",
                f"{iv}: {cf}/{ct} download chunk(s) failed",
                "; ".join(st.get("error_samples") or ["Yahoo Finance returned empty/error after retries"]),
                "Check GitHub Actions logs for Yahoo rate limits (429) or network errors; re-run with full_refresh=true or lower BATCH_SIZE (e.g. 25).",
            )
        if st.get("cache_fallback"):
            sev = "error" if market_open else "info"
            _add_issue(
                sev,
                f"CACHE_FALLBACK_{iv.upper()}",
                f"{iv}: Yahoo returned 0 new bars — using cached history",
                "Market is open yet Yahoo Finance returned empty bars." if market_open else "Expected outside NSE trading hours / holiday.",
                "If market is open, check Yahoo Finance status or re-run workflow with full_refresh=true." if market_open else "No action needed on holidays/weekends.",
            )

    # Completely missing tickers
    if failed:
        ratio = len(failed) / max(1, total)
        sev = "error" if ratio >= 0.10 else "warn"
        _add_issue(
            sev,
            "MISSING_TICKERS",
            f"{len(failed)}/{total} ticker(s) returned no usable data",
            "Missing across all timeframes: " + ", ".join(failed[:12]) + ("…" if len(failed) > 12 else ""),
            "Verify symbol on Yahoo Finance (delisted/renamed/SME?) or remove invalid symbols from universe.csv / build_universe.py.",
            tickers=sorted(failed),
        )

    # Per-timeframe coverage & stale ticker detection
    for tdef in TIMEFRAMES:
        tf_id = tdef["id"]
        frames = tf_frames.get(tf_id, {})
        ok_n = len(frames)
        if not frames:
            _HEALTH["tf_stats"][tf_id] = {"ok": 0, "expected": total, "latest_bar": "", "stale_count": 0}
            _add_issue(
                "error",
                f"TF_EMPTY_{tf_id}",
                f"{tf_id}: No data available for any ticker",
                "All tickers had fewer than the minimum required bars or failed to download.",
                "Check fetch logs for this interval and re-run with FULL_REFRESH=1.",
            )
            continue

        bar_counts: dict[str, int] = {}
        ticker_bars: dict[str, str] = {}
        for t, df in frames.items():
            ts_str = _fmt_ts(df.index[-1], tf_id)
            ticker_bars[t] = ts_str
            bar_counts[ts_str] = bar_counts.get(ts_str, 0) + 1
        cohort_bar = max(bar_counts.items(), key=lambda kv: kv[1])[0]
        stale_tks = sorted([t for t, ts in ticker_bars.items() if ts < cohort_bar])
        if tf_id == "1M":
            stale_tks = [t for t in stale_tks if ticker_bars[t][:7] < cohort_bar[:7]]

        _HEALTH["tf_stats"][tf_id] = {
            "ok": ok_n,
            "expected": total,
            "latest_bar": cohort_bar,
            "stale_count": len(stale_tks),
            "stale_sample": stale_tks[:10],
        }
        if stale_tks and tf_id in {"30m", "1h", "2h", "4h", "1D"}:
            sev = "warn" if len(stale_tks) < max(5, int(0.05 * total)) else "error"
            _add_issue(
                sev,
                f"STALE_{tf_id}",
                f"{tf_id}: {len(stale_tks)} ticker(s) lagging behind {cohort_bar}",
                f"Sample lagging tickers: {', '.join(stale_tks[:10])}" + ("…" if len(stale_tks) > 10 else ""),
                "Often caused by trading halt, illiquid session, or Yahoo lag. Re-run with full_refresh=true if persistent.",
                tickers=stale_tks,
            )

    return dict(_HEALTH)


def notify_health_errors(health: dict[str, Any]) -> None:
    """Send a throttled Telegram ops alert when RUN_MODE hits critical fetch/data errors."""
    errs = [i for i in health.get("issues", []) if i.get("severity") == "error"]
    if not errs:
        return
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    state = load_state()
    now_ts = time.time()
    fp = "|".join(sorted(i["code"] for i in errs))
    state_key = f"__HEALTH_ERR__|{RUN_MODE}|{fp}"
    last_sent = float(state.get(state_key, "0") or 0)
    if (now_ts - last_sent) < ERROR_ALERT_COOLDOWN_MIN * 60:
        log.info("Skipping duplicate health error Telegram alert (cooldown active)")
        return
    lines = [
        f"⚠️ <b>Signal Data Health Alert ({html.escape(RUN_MODE.upper())})</b>",
        f"Checked: {html.escape(str(health.get('checked_ist', '')))} IST | Elapsed: {health.get('elapsed_s', 0)}s",
        "",
    ]
    for e in errs[:6]:
        lines.append(f"• <b>{html.escape(e['title'])}</b>\n  {html.escape(e['detail'])}\n  <i>Fix: {html.escape(e['fix'])}</i>")
    if send_telegram("\n".join(lines)):
        state[state_key] = str(int(now_ts))
        save_state(state)


# ----------------------------------------------------------------------------
# 5b. Precious Metals (Gold & Silver) Macro & News Fetcher
# ----------------------------------------------------------------------------
_TROY_OZ_GRAMS = 31.1034768

_FALLBACK_GOLD_NEWS: list[dict[str, str]] = [
    {
        "title": "Higher-for-Longer Fed Policy Pressures Non-Yielding Bullion",
        "source": "Macro Briefing",
        "date": "2026-12-27",
        "cat": "Fed & Rates",
        "sentiment": "bearish",
        "summary": "Sticky inflation readings have kept rate-hike / extended-pause pricing elevated, pushing US Treasury yields and real rates higher — raising the opportunity cost of holding gold.",
        "url": "",
    },
    {
        "title": "US Dollar Index Near Multi-Month Highs Weighs on USD Spot Gold",
        "source": "Macro Briefing",
        "date": "2026-12-26",
        "cat": "USD & Yields",
        "sentiment": "bearish",
        "summary": "DXY holding around the 106 level acts as a near-term headwind for COMEX gold in USD terms, though INR weakness cushions domestic Indian prices.",
        "url": "",
    },
    {
        "title": "Emerging-Market Central Banks Keep Diversifying Reserves into Gold",
        "source": "World Gold Council",
        "date": "2026-12-22",
        "cat": "Central Banks",
        "sentiment": "bullish",
        "summary": "Persistent sovereign accumulation provides a structural floor below gold despite western ETF outflows and restrictive global monetary liquidity.",
        "url": "",
    },
    {
        "title": "India Customs Duty at 15% + 3% GST Supports Domestic Landed Premium",
        "source": "India Policy",
        "date": "2026-12-20",
        "cat": "India / Policy",
        "sentiment": "mixed",
        "summary": "With 10% BCD + 5% AIDC customs duty and 3% GST, physical gold in India trades well above raw USD-to-INR spot. Pre-budget lobbying focuses on EGR clarifications and duty rationalization.",
        "url": "",
    },
    {
        "title": "Subdued VIX Signals Risk-On Equity Positioning Ahead of 2027",
        "source": "Markets Desk",
        "date": "2026-12-19",
        "cat": "Geopolitics",
        "sentiment": "neutral",
        "summary": "Low equity volatility has reduced immediate safe-haven urgency, creating gradual consolidation phases that long-term accumulators often use to stagger entries.",
        "url": "",
    },
]

_FALLBACK_SILVER_NEWS: list[dict[str, str]] = [
    {
        "title": "Global Silver Headed for Sixth Consecutive Annual Supply Deficit",
        "source": "Silver Institute",
        "date": "2026-12-26",
        "cat": "Industrial / Solar",
        "sentiment": "bullish",
        "summary": "Structural demand continues to outpace flat mine production (most silver is mined as a byproduct of copper, lead, and zinc), keeping multi-year physical tightness intact.",
        "url": "",
    },
    {
        "title": "Solar PV Thrifting Moderates Peak Silver Loading per Panel",
        "source": "Industrial Metals",
        "date": "2026-12-23",
        "cat": "Industrial / Solar",
        "sentiment": "mixed",
        "summary": "Earlier 2026 price spikes pushed solar manufacturers to reduce silver paste per cell, cooling incremental growth even as total global solar capacity expands.",
        "url": "",
    },
    {
        "title": "Gold-to-Silver Ratio Rebounds to Mid-80s After Early-Year Compression",
        "source": "Metals Strategy",
        "date": "2026-12-24",
        "cat": "USD & Yields",
        "sentiment": "bullish",
        "summary": "Silver fell harder than gold during the H2 tightening pullback, pushing GSR back into the mid-80s — historically a zone where silver looks relatively undervalued vs gold.",
        "url": "",
    },
    {
        "title": "Restrictive Global Yields & Strong USD Cap Speculative Silver Rally",
        "source": "Macro Briefing",
        "date": "2026-12-25",
        "cat": "Fed & Rates",
        "sentiment": "bearish",
        "summary": "High real yields and global growth fears affect silver through both its monetary beta and industrial demand sensitivity, keeping volatility 2–3x higher than gold.",
        "url": "",
    },
    {
        "title": "India Silver Import Duty (15%) & 3% GST Elevate Retail Per-Kg Cost",
        "source": "India Policy",
        "date": "2026-12-20",
        "cat": "India / Policy",
        "sentiment": "mixed",
        "summary": "Domestic silver prices reflect international spot converted at USD/INR plus 15% import duty and 3% GST, making liquid ETFs efficient for large core allocations.",
        "url": "",
    },
]


def _classify_metal_news(title: str, metal: str) -> tuple[str, str]:
    t = title.lower()
    if any(k in t for k in ("fed", "fomc", "rate", "powell", "inflation", "cpi", "pce", "ecb", "boe", "boj")):
        cat = "Fed & Rates"
    elif any(k in t for k in ("central bank", "reserve", "rbi", "pboc", "sovereign", "tonnes")):
        cat = "Central Banks"
    elif any(k in t for k in ("india", "rupee", "inr", "duty", "tariff", "gst", "budget", "mcx", "diwali", "wedding")):
        cat = "India / Policy"
    elif any(k in t for k in ("solar", "pv", "industrial", "deficit", "mine", "ev", "copper", "supply", "electronics")):
        cat = "Industrial / Solar"
    elif any(k in t for k in ("war", "tariff", "sanction", "geopolit", "middle east", "china", "safe-haven", "haven", "crisis")):
        cat = "Geopolitics"
    else:
        cat = "USD & Yields"

    bull_words = ("surge", "rally", "jump", "gain", "rise", "high", "bull", "deficit", "buy", "demand", "cut", "dovish", "support", "rebound", "inflow", "accumulate")
    bear_words = ("drop", "fall", "plunge", "slide", "slump", "low", "bear", "hawkish", "hike", "selloff", "outflow", "pressure", "loss", "retreat", "thrift")
    b = sum(1 for w in bull_words if w in t)
    s = sum(1 for w in bear_words if w in t)
    sent = "bullish" if b > s else ("bearish" if s > b else "neutral")
    return cat, sent


def _fetch_rss_news(query: str, metal: str, limit: int = 8) -> list[dict[str, str]]:
    """Fetch recent headlines via Google News RSS using stdlib XML parsing."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    from urllib.parse import quote_plus

    url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    items: list[dict[str, str]] = []
    try:
        resp = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0 (compatible; SignalDashboard/1.0)"})
        if resp.status_code != 200 or not resp.text:
            return []
        root = ET.fromstring(resp.text)
        for el in root.findall("./channel/item")[:limit]:
            raw_title = (el.findtext("title") or "").strip()
            link = (el.findtext("link") or "").strip()
            pub = (el.findtext("pubDate") or "").strip()
            source = (el.findtext("source") or "News").strip()
            if not raw_title:
                continue
            title = re.sub(r"\s+-\s+[^-]+$", "", raw_title).strip()
            date_str = ""
            if pub:
                try:
                    date_str = parsedate_to_datetime(pub).strftime("%Y-%m-%d")
                except Exception:
                    date_str = pub[:16]
            cat, sent = _classify_metal_news(title, metal)
            items.append({
                "title": title,
                "source": source,
                "date": date_str,
                "cat": cat,
                "sentiment": sent,
                "summary": "",
                "url": link,
            })
    except Exception as exc:
        log.warning("Metals RSS news fetch failed (%s): %s", metal, exc)
    return items


def _pct_change_n(s: pd.Series, bars: int) -> float | None:
    if s is None or len(s) <= bars:
        return None
    cur = float(s.iloc[-1])
    prev = float(s.iloc[-(bars + 1)])
    if prev == 0 or math.isnan(cur) or math.isnan(prev):
        return None
    return round(((cur / prev) - 1.0) * 100.0, 2)


def _downsample_series(df: pd.DataFrame, col: str = "Close", max_pts: int = 120) -> list[list[Any]]:
    if df is None or df.empty:
        return []
    s = df[col].dropna()
    if s.empty:
        return []
    step = max(1, math.ceil(len(s) / max_pts))
    pts = []
    idxs = list(range(0, len(s), step))
    if idxs[-1] != len(s) - 1:
        idxs.append(len(s) - 1)
    for i in idxs:
        ts = s.index[i]
        d = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else str(ts)[:10]
        pts.append([d, round(float(s.iloc[i]), 3)])
    return pts


def _metal_stats(df: pd.DataFrame | None, ticker: str, etf_df: pd.DataFrame | None = None, etf_ticker: str = "") -> dict[str, Any] | None:
    if df is None or len(df) < 30:
        return None
    c = df["Close"].dropna()
    if c.empty:
        return None
    price = float(c.iloc[-1])
    prev = float(c.iloc[-2]) if len(c) >= 2 else price
    tail_1y = df.iloc[-252:] if len(df) >= 252 else df
    high_52w = float(tail_1y["High"].max())
    low_52w = float(tail_1y["Low"].min())
    dd_52w = round(((price / high_52w) - 1.0) * 100.0, 2) if high_52w > 0 else 0.0

    s50 = float(c.rolling(50).mean().iloc[-1]) if len(c) >= 50 else None
    s200 = float(c.rolling(200).mean().iloc[-1]) if len(c) >= 200 else None
    e50 = float(ema(c, 50).iloc[-1]) if len(c) >= 50 else None
    e200 = float(ema(c, 200).iloc[-1]) if len(c) >= 200 else None
    rsi_s = pine_rsi(c, 14)
    rsi14 = round(float(rsi_s.iloc[-1]), 1) if not rsi_s.empty and not math.isnan(float(rsi_s.iloc[-1])) else None
    adx_val = None
    try:
        _, _, adx_s = pine_dmi(df, 14, 14)
        v = float(adx_s.iloc[-1])
        adx_val = round(v, 1) if not math.isnan(v) else None
    except Exception:
        pass
    atr_pct = None
    try:
        tr = true_range(df, True)
        atr14 = float(rma(tr, 14).iloc[-1])
        if price > 0 and not math.isnan(atr14):
            atr_pct = round((atr14 / price) * 100.0, 2)
    except Exception:
        pass
    vol_30d = None
    try:
        rets = c.pct_change().dropna().iloc[-30:]
        if len(rets) >= 15:
            vol_30d = round(float(rets.std() * math.sqrt(252) * 100.0), 1)
    except Exception:
        pass

    sig_obj: dict[str, Any] = {}
    if len(df) >= 60:
        try:
            sig_df = compute_signals(df)
            sm = compact_tf_summary(sig_df, "1D")
            sig_obj = {"s": sm["s"], "bs": sm["bs"], "ss": sm["ss"], "ns": sm["ns"], "ts": sm["ts"]}
        except Exception:
            pass

    etf_obj: dict[str, Any] = {}
    if etf_df is not None and len(etf_df) >= 20:
        ec = etf_df["Close"].dropna()
        if not ec.empty:
            ep = float(ec.iloc[-1])
            echg = _pct_change_n(ec, 1)
            ersi_s = pine_rsi(ec, 14)
            ersi = round(float(ersi_s.iloc[-1]), 1) if not ersi_s.empty and not math.isnan(float(ersi_s.iloc[-1])) else None
            es = ""
            ebs = ess = None
            if len(etf_df) >= 60:
                try:
                    esm = compact_tf_summary(compute_signals(etf_df), "1D")
                    es, ebs, ess = esm["s"], esm["bs"], esm["ss"]
                except Exception:
                    pass
            etf_obj = {"ticker": etf_ticker, "price": round(ep, 2), "chg_1d": echg, "s": es, "bs": ebs, "ss": ess, "rsi14": ersi}

    return {
        "ticker": ticker,
        "price_usd": round(price, 3),
        "prev_usd": round(prev, 3),
        "chg_1d": _pct_change_n(c, 1),
        "chg_1w": _pct_change_n(c, 5),
        "chg_1m": _pct_change_n(c, 21),
        "chg_3m": _pct_change_n(c, 63),
        "chg_6m": _pct_change_n(c, 126),
        "chg_1y": _pct_change_n(c, min(252, len(c) - 1)),
        "high_52w": round(high_52w, 2),
        "low_52w": round(low_52w, 2),
        "dd_52w": dd_52w,
        "sma50": round(s50, 2) if s50 is not None else None,
        "sma200": round(s200, 2) if s200 is not None else None,
        "ema50": round(e50, 2) if e50 is not None else None,
        "ema200": round(e200, 2) if e200 is not None else None,
        "rsi14": rsi14,
        "adx14": adx_val,
        "atr_pct": atr_pct,
        "volatility_30d": vol_30d,
        "signal": sig_obj,
        "etf": etf_obj,
        "history": _downsample_series(tail_1y, "Close", 120),
    }


def fetch_metals_data() -> dict[str, Any] | None:
    """Fetch live Gold, Silver, Gold/Silver ratio, macro drivers, ETFs & news headlines."""
    if not FETCH_METALS:
        return None
    t0 = time.time()
    symbols = [
        "GC=F", "SI=F", "INR=X", "DX-Y.NYB", "^TNX", "CL=F", "^GSPC", "^VIX", "^NSEI", "HG=F",
        "GOLDBEES.NS", "SILVERBEES.NS",
    ]
    try:
        raw = yf.download(
            tickers=" ".join(symbols),
            period="2y",
            interval="1d",
            group_by="ticker",
            auto_adjust=True,
            threads=True,
            progress=False,
        )
    except Exception as exc:
        log.warning("Metals yfinance download failed: %s", exc)
        return None

    frames: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        df = _extract_ticker_df(raw, sym, single=(len(symbols) == 1))
        if df is not None and not df.empty:
            frames[sym] = df

    gold_stats = _metal_stats(frames.get("GC=F"), "GC=F", frames.get("GOLDBEES.NS"), "GOLDBEES.NS")
    silver_stats = _metal_stats(frames.get("SI=F"), "SI=F", frames.get("SILVERBEES.NS"), "SILVERBEES.NS")
    if not gold_stats or not silver_stats:
        log.warning("Metals fetch incomplete (gold=%s, silver=%s) — skipping metals update", bool(gold_stats), bool(silver_stats))
        return None

    def _macro_entry(sym: str, label: str, unit: str) -> dict[str, Any]:
        df = frames.get(sym)
        if df is None or df.empty:
            return {"label": label, "ticker": sym, "price": None, "chg_1d": None, "chg_1m": None, "chg_3m": None, "unit": unit}
        c = df["Close"].dropna()
        return {
            "label": label,
            "ticker": sym,
            "price": round(float(c.iloc[-1]), 3),
            "chg_1d": _pct_change_n(c, 1),
            "chg_1m": _pct_change_n(c, 21),
            "chg_3m": _pct_change_n(c, 63),
            "unit": unit,
        }

    # Gold / Silver Ratio aligned on common dates
    gsr_cur = round(gold_stats["price_usd"] / silver_stats["price_usd"], 2) if silver_stats["price_usd"] > 0 else 0.0
    gsr_hist: list[list[Any]] = []
    gsr_avg = gsr_min = gsr_max = gsr_chg_1d = None
    g_df, s_df = frames.get("GC=F"), frames.get("SI=F")
    if g_df is not None and s_df is not None:
        g_idx = g_df["Close"].copy()
        s_idx = s_df["Close"].copy()
        g_dt = pd.to_datetime(g_idx.index)
        s_dt = pd.to_datetime(s_idx.index)
        g_idx.index = (g_dt.tz_localize(None) if g_dt.tz is not None else g_dt).normalize()
        s_idx.index = (s_dt.tz_localize(None) if s_dt.tz is not None else s_dt).normalize()
        g_idx = g_idx[~g_idx.index.duplicated(keep="last")]
        s_idx = s_idx[~s_idx.index.duplicated(keep="last")]
        aligned = pd.concat([g_idx.rename("g"), s_idx.rename("s")], axis=1).dropna()
        aligned = aligned[aligned["s"] > 0]
        if not aligned.empty:
            ratio_s = (aligned["g"] / aligned["s"]).iloc[-252:]
            gsr_cur = round(float(ratio_s.iloc[-1]), 2)
            gsr_avg = round(float(ratio_s.mean()), 2)
            gsr_min = round(float(ratio_s.min()), 2)
            gsr_max = round(float(ratio_s.max()), 2)
            gsr_chg_1d = _pct_change_n(ratio_s, 1)
            step = max(1, math.ceil(len(ratio_s) / 120))
            idxs = list(range(0, len(ratio_s), step))
            if idxs[-1] != len(ratio_s) - 1:
                idxs.append(len(ratio_s) - 1)
            gsr_hist = [[ratio_s.index[i].strftime("%Y-%m-%d"), round(float(ratio_s.iloc[i]), 2)] for i in idxs]

    gold_news = _fetch_rss_news("gold price macro Fed central bank OR bullion", "gold", limit=8)
    silver_news = _fetch_rss_news("silver price industrial solar deficit OR bullion", "silver", limit=8)
    now_ist = datetime.now(timezone.utc).astimezone(IST).strftime("%Y-%m-%d %H:%M")

    result = {
        "updated_ist": now_ist,
        "source": "live",
        "troy_oz_g": _TROY_OZ_GRAMS,
        "india_duty_pct": METALS_INDIA_DUTY_PCT,
        "india_gst_pct": METALS_INDIA_GST_PCT,
        "usd_inr": _macro_entry("INR=X", "USD / INR", "₹"),
        "gsr": {
            "current": gsr_cur,
            "chg_1d": gsr_chg_1d,
            "avg_1y": gsr_avg,
            "min_1y": gsr_min,
            "max_1y": gsr_max,
            "history": gsr_hist,
        },
        "gold": gold_stats,
        "silver": silver_stats,
        "macro": {
            "dxy": _macro_entry("DX-Y.NYB", "US Dollar Index (DXY)", ""),
            "us10y": _macro_entry("^TNX", "US 10Y Treasury Yield", "%"),
            "inr": _macro_entry("INR=X", "USD / INR", "₹"),
            "crude": _macro_entry("CL=F", "WTI Crude Oil", "$"),
            "spx": _macro_entry("^GSPC", "S&P 500", ""),
            "vix": _macro_entry("^VIX", "CBOE VIX (Fear)", ""),
            "nifty": _macro_entry("^NSEI", "NIFTY 50", ""),
            "copper": _macro_entry("HG=F", "COMEX Copper", "$/lb"),
        },
        "news": {
            "gold": gold_news if gold_news else _FALLBACK_GOLD_NEWS,
            "silver": silver_news if silver_news else _FALLBACK_SILVER_NEWS,
        },
    }
    log.info(
        "Fetched metals data in %.1fs | Gold $%.1f | Silver $%.2f | GSR %.2f | USD/INR %.2f | News G:%d S:%d",
        time.time() - t0, gold_stats["price_usd"], silver_stats["price_usd"], gsr_cur,
        result["usd_inr"]["price"] or 0.0, len(result["news"]["gold"]), len(result["news"]["silver"]),
    )
    return result


# ----------------------------------------------------------------------------
# 6. Build Payload & Generate Static HTML Dashboard
# ----------------------------------------------------------------------------
def build_html(payload: dict[str, Any]) -> str:
    """Inject compact JSON payload into the 4-page dark-mode static HTML template."""
    data_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    return DASHBOARD_TEMPLATE.replace("__SIGNAL_DATA_JSON__", data_json)


DASHBOARD_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Signal — NSE Multi-Timeframe Screener & Backtest Terminal</title>
<style>
  :root {
    --bg: #080c14;
    --surface: #0f172a;
    --surface-2: #152038;
    --surface-3: #1b2844;
    --border: #22304b;
    --border-bright: #33476b;
    --text: #e2e8f0;
    --text-dim: #94a3b8;
    --text-muted: #64748b;
    --buy: #10b981;
    --buy-bg: rgba(16, 185, 129, 0.14);
    --buy-bd: rgba(16, 185, 129, 0.38);
    --sell: #f43f5e;
    --sell-bg: rgba(244, 63, 94, 0.14);
    --sell-bd: rgba(244, 63, 94, 0.38);
    --none: #64748b;
    --none-bg: rgba(100, 116, 139, 0.12);
    --warn: #f59e0b;
    --warn-bg: rgba(245, 158, 11, 0.14);
    --accent: #38bdf8;
    --accent-bg: rgba(56, 189, 248, 0.14);
    --radius: 10px;
    --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0;
    background: var(--bg); color: var(--text);
    font-family: system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
    font-size: 13px; line-height: 1.45;
  }
  .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
  a { color: var(--accent); text-decoration: none; }

  /* Header & Tabs */
  header.topbar {
    position: sticky; top: 0; z-index: 40;
    background: rgba(8, 12, 20, 0.94);
    backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border);
    padding: 7px 14px;
  }
  .topbar-inner {
    width: 100%; max-width: 100%; margin: 0;
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; flex-wrap: wrap;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand-logo {
    width: 32px; height: 32px; border-radius: 8px;
    background: linear-gradient(135deg, #0ea5e9, #10b981);
    display: flex; align-items: center; justify-content: center;
    font-weight: 800; color: #051118; font-size: 16px;
  }
  .brand h1 { margin: 0; font-size: 15px; font-weight: 700; letter-spacing: .2px; }
  .brand-sub { font-size: 11px; color: var(--text-dim); }
  nav.tabs { display: flex; gap: 5px; flex-wrap: wrap; }
  nav.tabs button {
    border: 1px solid var(--border); background: var(--surface); color: var(--text-dim);
    padding: 6px 12px; border-radius: 8px; font-size: 12px; font-weight: 600;
    cursor: pointer; display: inline-flex; align-items: center; gap: 6px;
    transition: all .15s ease;
  }
  nav.tabs button:hover { color: var(--text); border-color: var(--border-bright); }
  nav.tabs button.active {
    background: var(--accent-bg); color: var(--accent);
    border-color: rgba(56, 189, 248, 0.5);
  }
  .tab-count {
    font-size: 10px; padding: 1px 6px; border-radius: 99px;
    background: var(--surface-3); color: var(--text);
  }
  .meta-pill {
    font-size: 11px; color: var(--text-dim);
    background: var(--surface); border: 1px solid var(--border);
    padding: 4px 10px; border-radius: 99px;
    display: inline-flex; align-items: center; gap: 6px;
  }
  .dot-live { width: 7px; height: 7px; border-radius: 50%; background: var(--buy); box-shadow: 0 0 8px var(--buy); }
  .health-pill {
    font-size: 11px; font-weight: 700; cursor: pointer;
    padding: 4px 10px; border-radius: 99px;
    border: 1px solid var(--border); background: var(--surface); color: var(--text-dim);
    display: inline-flex; align-items: center; gap: 5px; transition: all .15s ease;
  }
  .health-pill:hover { border-color: var(--border-bright); }
  .health-pill.ok { background: var(--buy-bg); color: var(--buy); border-color: var(--buy-bd); }
  .health-pill.warn { background: var(--warn-bg); color: #fcd34d; border-color: rgba(245,158,11,.4); }
  .health-pill.error { background: var(--sell-bg); color: #fda4af; border-color: var(--sell-bd); }

  /* Layout */
  main.container { width: 100%; max-width: 100%; margin: 0; padding: 10px 14px 20px; }
  .page { display: none; }
  .page.active { display: block; }

  /* KPI Cards — exact 6-column symmetry */
  .kpi-grid {
    display: grid; grid-template-columns: repeat(6, minmax(0, 1fr));
    gap: 8px; margin-bottom: 8px;
  }
  .kpi {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 9px; padding: 9px 12px;
    display: flex; flex-direction: column; justify-content: center;
  }
  .kpi-label { font-size: 10px; color: var(--text-dim); text-transform: uppercase; letter-spacing: .45px; }
  .kpi-val { font-size: 18px; font-weight: 700; margin-top: 2px; font-family: var(--font-mono); line-height: 1.2; }
  .kpi-sub { font-size: 10.5px; color: var(--text-muted); margin-top: 2px; }

  /* Tile-based Filter Panel */
  .filter-panel {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 9px; padding: 8px 10px; margin-bottom: 8px;
    display: flex; flex-direction: column; gap: 6px;
  }
  .filter-row {
    display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px;
  }
  .tile-group {
    display: inline-flex; flex-wrap: wrap; align-items: center; gap: 4px;
  }
  .tile-lbl {
    font-size: 9.5px; font-weight: 700; color: var(--text-muted);
    text-transform: uppercase; letter-spacing: .45px; margin-right: 2px;
  }
  .tile {
    background: var(--bg); color: var(--text-dim);
    border: 1px solid var(--border); border-radius: 6px;
    padding: 3px 8px; font-size: 11px; font-weight: 600;
    cursor: pointer; transition: all .12s ease;
    display: inline-flex; align-items: center; gap: 4px;
    user-select: none; white-space: nowrap;
  }
  .tile:hover { color: var(--text); border-color: var(--border-bright); background: var(--surface-2); }
  .tile.active {
    background: var(--accent-bg); color: var(--accent);
    border-color: rgba(56, 189, 248, 0.55);
  }
  .tile.active.t-buy { background: var(--buy-bg); color: var(--buy); border-color: var(--buy-bd); }
  .tile.active.t-sell { background: var(--sell-bg); color: #fda4af; border-color: var(--sell-bd); }
  .tile.active.t-warn { background: var(--warn-bg); color: #fcd34d; border-color: rgba(245,158,11,.45); }
  .tile .tc {
    font-size: 9.5px; font-family: var(--font-mono);
    opacity: .78; background: rgba(255,255,255,.06);
    padding: 0 4px; border-radius: 99px;
  }
  .tile-scroll {
    display: flex; flex-wrap: wrap; gap: 4px;
  }

  /* Score Stepper & Inputs */
  .stepper {
    display: inline-flex; align-items: center;
    background: var(--bg); border: 1px solid var(--border); border-radius: 7px; overflow: hidden;
  }
  .stepper button {
    border: none; background: var(--surface-2); color: var(--text);
    width: 24px; height: 24px; cursor: pointer; font-weight: 800; font-size: 13px;
  }
  .stepper button:hover { background: var(--surface-3); color: var(--accent); }
  .stepper span.st-val {
    min-width: 26px; text-align: center; font-family: var(--font-mono);
    font-weight: 700; font-size: 12px; padding: 0 4px;
  }
  input.search, .inline-input, .btn {
    background: var(--bg); color: var(--text);
    border: 1px solid var(--border); border-radius: 7px;
    padding: 5px 10px; font-size: 12px; outline: none;
  }
  input.search { min-width: 200px; }
  input.search:focus, .inline-input:focus { border-color: var(--accent); }
  .btn {
    cursor: pointer; font-weight: 600; transition: all .15s ease;
    display: inline-flex; align-items: center; gap: 5px; background: var(--surface-2);
  }
  .btn:hover { border-color: var(--border-bright); background: var(--surface-3); }
  .btn-primary { background: var(--accent-bg); border-color: rgba(56,189,248,.45); color: var(--accent); }
  .btn-buy { background: var(--buy-bg); border-color: var(--buy-bd); color: var(--buy); }
  .btn-sell { background: var(--sell-bg); border-color: var(--sell-bd); color: var(--sell); }
  .btn-sm { padding: 3px 8px; font-size: 11px; border-radius: 6px; }
  .spacer { flex: 1; }
  .custom-tag {
    font-size: 9.5px; font-weight: 700; padding: 1px 6px; border-radius: 99px;
    background: var(--warn-bg); color: #fcd34d; border: 1px solid rgba(245,158,11,.35);
  }

  /* Breadth & Insights — symmetric 50/50 split & full-width action chips */
  .insights-grid {
    display: grid; grid-template-columns: 1fr 1fr;
    gap: 8px; margin-bottom: 8px; align-items: stretch;
  }
  .insight-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 9px; padding: 9px 11px;
    display: flex; flex-direction: column; justify-content: center;
  }
  .insight-title {
    font-size: 10px; font-weight: 700; color: var(--text-dim);
    text-transform: uppercase; letter-spacing: .45px; margin-bottom: 6px;
    display: flex; justify-content: space-between; align-items: center;
  }
  .action-chips {
    display: grid; grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 6px; flex: 1; align-items: stretch;
  }
  .action-chip {
    background: var(--bg); border: 1px solid var(--border); color: var(--text);
    border-radius: 7px; padding: 7px 9px; cursor: pointer;
    display: flex; flex-direction: column; justify-content: center; align-items: flex-start; gap: 2px;
    min-width: 0; transition: all .15s ease; text-align: left;
  }
  .action-chip:hover { border-color: var(--border-bright); background: var(--surface-2); }
  .action-chip.active { border-color: var(--accent); background: var(--accent-bg); }
  .action-chip .c-lbl { font-size: 10px; color: var(--text-dim); font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; width: 100%; }
  .action-chip .c-val { font-size: 18px; font-weight: 800; font-family: var(--font-mono); line-height: 1.1; }
  .action-chip .c-sub { font-size: 9.5px; color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; width: 100%; }

  .breadth-row {
    display: grid; grid-template-columns: 32px 1fr 68px; align-items: center;
    gap: 7px; margin-bottom: 3px; cursor: pointer; padding: 1px 4px; border-radius: 4px;
  }
  .breadth-row:last-child { margin-bottom: 0; }
  .breadth-row:hover { background: var(--surface-2); }
  .breadth-row.active { background: var(--accent-bg); }
  .breadth-bar {
    height: 9px; border-radius: 99px; overflow: hidden;
    display: flex; background: var(--bg); border: 1px solid rgba(34,48,75,.5);
  }
  .breadth-seg-b { background: var(--buy); }
  .breadth-seg-n { background: #334155; }
  .breadth-seg-s { background: var(--sell); }

  /* TF comparison cards (Page 2) — exact 7-column symmetry */
  .tf-strip {
    display: grid; grid-template-columns: repeat(7, minmax(0, 1fr));
    gap: 7px; margin-bottom: 8px;
  }
  .tf-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px 10px; cursor: pointer; transition: all .15s ease;
  }
  .tf-card:hover { border-color: var(--border-bright); }
  .tf-card.active { border-color: var(--accent); background: var(--accent-bg); }
  .tf-card-head { display: flex; justify-content: space-between; align-items: center; font-weight: 700; font-size: 12px; }
  .tf-card-pnl { font-family: var(--font-mono); font-size: 14px; font-weight: 700; margin: 3px 0 2px; }
  .tf-card-meta { font-size: 10.5px; color: var(--text-dim); display: flex; justify-content: space-between; gap: 4px; }

  /* Tables */
  .table-wrap {
    overflow-x: auto; background: var(--surface);
    border: 1px solid var(--border); border-radius: 9px;
  }
  table { width: 100%; border-collapse: collapse; font-size: 11.8px; line-height: 1.32; }
  th, td {
    padding: 5px 7px; border-bottom: 1px solid rgba(34, 48, 75, 0.65);
    text-align: center; white-space: nowrap; vertical-align: middle;
  }
  thead th {
    background: var(--surface-2); color: var(--text-dim);
    font-weight: 600; font-size: 10.5px; text-transform: uppercase;
    letter-spacing: .35px; position: sticky; top: 0; z-index: 5; user-select: none;
  }
  thead th.sortable { cursor: pointer; }
  thead th.sortable:hover { color: var(--text); }
  thead tr.group-head th {
    background: #111b2f; font-size: 10.5px; padding: 4px 6px;
    border-bottom: 1px solid var(--border); color: var(--accent);
  }
  .sub-h { font-size: 10px !important; padding: 4px 5px !important; }
  td.left, th.left { text-align: left; }
  td.right, th.right { text-align: right; }
  tbody tr.data-row:hover { background: rgba(30, 41, 59, 0.55); }
  tbody tr.data-row.has-open { background: rgba(56, 189, 248, 0.04); }
  tbody tr.detail-row td {
    background: #0b1220; text-align: left; white-space: normal;
    padding: 12px 14px; border-bottom: 2px solid var(--border-bright);
  }
  .grp-l { border-left: 1px solid var(--border-bright); }
  .sticky-col { position: sticky; left: 0; z-index: 2; background: var(--surface); }
  thead th.sticky-col { z-index: 7; background: var(--surface-2); }
  tbody tr.data-row:hover .sticky-col { background: #17233a; }

  .tk-wrap { display: flex; align-items: center; gap: 6px; }
  .exp-btn {
    width: 18px; height: 18px; border-radius: 4px;
    border: 1px solid var(--border); background: var(--bg);
    color: var(--text-dim); font-size: 10px; cursor: pointer;
    display: inline-flex; align-items: center; justify-content: center; padding: 0;
  }
  .exp-btn:hover { color: var(--text); border-color: var(--accent); }
  .tk-name { font-weight: 700; font-size: 12.5px; color: var(--text); }
  .tk-sub { font-size: 10.5px; color: var(--text-muted); max-width: 160px; overflow: hidden; text-overflow: ellipsis; }

  /* Badges & Colors */
  .pos { color: var(--buy); }
  .neg { color: var(--sell); }
  .muted { color: var(--text-muted); }
  .dim { color: var(--text-dim); }
  .warn { color: var(--warn); }

  .sig-pill {
    display: inline-block; min-width: 24px; padding: 2px 6px; border-radius: 5px;
    font-size: 10.5px; font-weight: 700; letter-spacing: .2px; border: 1px solid transparent;
  }
  .sig-B { background: var(--buy-bg); color: var(--buy); border-color: var(--buy-bd); }
  .sig-S { background: var(--sell-bg); color: var(--sell); border-color: var(--sell-bd); }
  .sig-N { background: var(--none-bg); color: var(--text-muted); border-color: rgba(100,116,139,.25); }
  .sig-X { background: transparent; color: #334155; }
  .sig-SL { background: rgba(245,158,11,.18); color: #fcd34d; border-color: rgba(245,158,11,.45); }
  .sig-mini {
    display: inline-block; width: 14px; height: 14px; line-height: 14px;
    border-radius: 3px; font-size: 9px; font-weight: 700; margin-left: 2px; text-align: center;
  }
  .sig-new {
    font-size: 9px; font-weight: 800; padding: 1px 4px; border-radius: 3px;
    background: var(--buy); color: #052e16; margin-left: 3px; vertical-align: middle;
  }
  .sig-new.sell { background: var(--sell); color: #fff; }
  .hist-strip { display: inline-flex; align-items: center; gap: 2px; margin-top: 2px; justify-content: center; }
  .best-tf { font-weight: 800; font-size: 11px; color: var(--accent); margin-right: 4px; }
  .best-sub { font-size: 10px; font-family: var(--font-mono); margin-top: 1px; }
  .cap-pill { font-size: 9.5px; font-weight: 700; padding: 1px 5px; border-radius: 4px; text-transform: uppercase; }
  .cap-LARGE { background: rgba(56,189,248,.16); color: #7dd3fc; }
  .cap-MID { background: rgba(168,85,247,.18); color: #d8b4fe; }
  .cap-SMALL { background: rgba(245,158,11,.18); color: #fcd34d; }
  .status-pill { font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 99px; }
  .status-OPEN { background: var(--accent-bg); color: var(--accent); border: 1px solid rgba(56,189,248,.4); }
  .status-CLOSED { background: rgba(148,163,184,.15); color: var(--text-dim); border: 1px solid var(--border); }
  .status-SL { background: var(--warn-bg); color: #fcd34d; border: 1px solid rgba(245,158,11,.45); }
  .jump-link {
    background: none; border: 1px solid var(--border); color: var(--accent);
    border-radius: 5px; padding: 1px 5px; font-size: 10px; font-weight: 600;
    cursor: pointer; margin-left: 3px;
  }
  .jump-link:hover { background: var(--accent-bg); border-color: var(--accent); }
  .stale-dot { color: var(--warn); font-size: 11px; margin-left: 3px; cursor: help; }

  /* Switches & Inline Trade Panel */
  .trade-toggle { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; }
  .switch { position: relative; display: inline-block; width: 32px; height: 18px; }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute; cursor: pointer; inset: 0;
    background: #1e293b; border: 1px solid var(--border-bright);
    border-radius: 99px; transition: .15s;
  }
  .slider:before {
    content: ""; position: absolute; height: 12px; width: 12px;
    left: 2px; bottom: 2px; background: #94a3b8; border-radius: 50%; transition: .15s;
  }
  .switch input:checked + .slider { background: var(--buy-bg); border-color: var(--buy); }
  .switch input:checked + .slider:before { transform: translateX(14px); background: var(--buy); }

  .trade-panel {
    background: var(--surface); border: 1px solid rgba(56, 189, 248, 0.35);
    border-radius: 9px; padding: 12px; margin-bottom: 12px;
  }
  .trade-panel-title {
    font-size: 12px; font-weight: 700; color: var(--accent);
    margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
  }
  .trade-form-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
    gap: 8px; align-items: end;
  }
  .field label { display: block; font-size: 10.5px; color: var(--text-dim); margin-bottom: 3px; }
  .field input, .field select {
    width: 100%; background: var(--bg); color: var(--text);
    border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px; font-size: 12px;
  }
  .ind-grid-table th, .ind-grid-table td { font-size: 11px; padding: 5px 7px; }

  /* Bars & Charts */
  .bar-bg {
    width: 64px; height: 6px; border-radius: 99px;
    background: var(--bg); overflow: hidden; display: inline-block; vertical-align: middle; margin-left: 5px;
  }
  .bar-fill { height: 100%; border-radius: 99px; }
  .chart-box {
    background: var(--bg); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px 10px; margin-bottom: 10px;
  }
  .chart-box svg { width: 100%; height: auto; display: block; }
  .chart-head {
    display: flex; justify-content: space-between; align-items: center;
    font-size: 10.5px; color: var(--text-dim); margin-bottom: 4px; flex-wrap: wrap; gap: 6px;
  }

  /* Analytics & Panels — symmetric 3-col grid */
  .analytics-grid {
    display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px; margin-bottom: 8px; align-items: stretch;
  }
  .panel {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 9px; padding: 10px 12px;
  }
  .panel h3 {
    margin: 0 0 8px; font-size: 12.5px; color: var(--text);
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px;
  }

  /* Backtest Trade Drilldown */
  .bt-sub-row { cursor: pointer; transition: background .12s; }
  .bt-sub-row:hover { background: rgba(56, 189, 248, 0.08); }
  .bt-sub-row.active-tf { background: rgba(56, 189, 248, 0.14); outline: 1px solid rgba(56, 189, 248, 0.4); }
  .bt-trades-box {
    margin-top: 8px; background: #0d1526;
    border: 1px solid rgba(56, 189, 248, 0.35); border-radius: 8px; padding: 9px 10px;
  }
  .bt-trades-head {
    display: flex; align-items: center; justify-content: space-between;
    flex-wrap: wrap; gap: 6px; margin-bottom: 7px;
  }
  .bt-trades-title { font-size: 12px; font-weight: 700; color: var(--accent); }
  .bt-mini-kpis {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(0, 1fr));
    gap: 6px; margin-bottom: 7px;
  }
  .bt-mini-kpi {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 8px;
  }
  .bt-mini-kpi .l { font-size: 9px; color: var(--text-muted); text-transform: uppercase; letter-spacing: .35px; }
  .bt-mini-kpi .v { font-size: 12.5px; font-weight: 700; font-family: var(--font-mono); margin-top: 1px; }
  .bt-tr-row { cursor: pointer; }
  .bt-tr-row:hover { background: rgba(56,189,248,.06); }
  .bt-tr-row.skipped { opacity: 0.42; text-decoration: line-through; }

  /* Guide Page — symmetric 50/50 & 4x2 grids */
  .guide-hero {
    background: linear-gradient(135deg, rgba(14,165,233,0.12), rgba(16,185,129,0.08));
    border: 1px solid var(--border-bright); border-radius: 9px;
    padding: 12px 15px; margin-bottom: 8px;
  }
  .guide-hero h2 { margin: 0 0 3px; font-size: 16px; }
  .guide-grid {
    display: grid; grid-template-columns: 1fr 1fr;
    gap: 8px; margin-bottom: 8px; align-items: stretch;
  }
  .sim-ind-btn {
    background: var(--bg); border: 1px solid var(--border); border-radius: 7px;
    padding: 6px 9px; cursor: pointer; text-align: left; color: var(--text);
    display: flex; justify-content: space-between; align-items: center; gap: 6px;
    transition: all .12s;
  }
  .sim-ind-btn:hover { border-color: var(--border-bright); }
  .sim-ind-btn.s-B { background: var(--buy-bg); border-color: var(--buy-bd); }
  .sim-ind-btn.s-S { background: var(--sell-bg); border-color: var(--sell-bd); }
  .sim-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; }
  .session-bar {
    display: grid; grid-template-columns: 2fr 2fr 2.25fr; gap: 4px; margin-top: 6px;
  }
  .session-bar.h4 { grid-template-columns: 4fr 2.25fr; }
  .sess-blk {
    background: var(--surface-2); border: 1px solid var(--border-bright);
    border-radius: 6px; padding: 6px 8px; text-align: center; font-size: 11px;
  }

  /* Watchlist star & Changelog timeline */
  .star-btn {
    background: none; border: none; padding: 0 2px; cursor: pointer;
    font-size: 13px; color: var(--text-muted); line-height: 1;
  }
  .star-btn:hover { color: #fcd34d; }
  .star-btn.on { color: #facc15; }
  /* Pure vertical Updates Journal Timeline */
  .cl-timeline-wrap {
    position: relative; padding-left: 132px; display: flex; flex-direction: column; gap: 12px;
  }
  .cl-timeline-wrap::before {
    content: ""; position: absolute; left: 108px; top: 8px; bottom: 8px;
    width: 2px; background: linear-gradient(180deg, var(--accent), rgba(34,48,75,.55));
  }
  .cl-item {
    position: relative; display: block;
  }
  .cl-date-col {
    position: absolute; left: -132px; top: 10px; width: 96px; text-align: right;
    font-family: var(--font-mono); font-size: 11px; color: var(--text-dim); font-weight: 600;
  }
  .cl-dot {
    position: absolute; left: -29px; top: 12px; width: 12px; height: 12px; border-radius: 50%;
    background: var(--accent); border: 2px solid var(--bg); box-shadow: 0 0 0 2px rgba(56,189,248,.28);
  }
  .cl-dot.feat { background: var(--buy); box-shadow: 0 0 0 2px rgba(16,185,129,.28); }
  .cl-dot.perf { background: var(--accent); box-shadow: 0 0 0 2px rgba(56,189,248,.28); }
  .cl-dot.fix { background: var(--warn); box-shadow: 0 0 0 2px rgba(245,158,11,.28); }
  .cl-dot.ops { background: #a855f7; box-shadow: 0 0 0 2px rgba(168,85,247,.28); }
  .cl-entry {
    background: var(--surface); border: 1px solid var(--border);
    border-left: 3px solid var(--accent); border-radius: 9px;
    padding: 11px 14px; margin-bottom: 0;
    transition: border-color .15s ease;
  }
  .cl-entry:hover { border-color: var(--border-bright); }
  .cl-entry.c-feat { border-left-color: var(--buy); }
  .cl-entry.c-perf { border-left-color: var(--accent); }
  .cl-entry.c-fix { border-left-color: var(--warn); }
  .cl-entry.c-ops { border-left-color: #a855f7; }
  .cl-head {
    display: flex; align-items: center; justify-content: space-between;
    gap: 8px; flex-wrap: wrap; margin-bottom: 5px;
  }
  .cl-badge {
    font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 99px;
    text-transform: uppercase; letter-spacing: .35px;
  }
  .cl-badge.feat { background: var(--buy-bg); color: var(--buy); border: 1px solid var(--buy-bd); }
  .cl-badge.perf { background: var(--accent-bg); color: var(--accent); border: 1px solid rgba(56,189,248,.4); }
  .cl-badge.fix { background: var(--warn-bg); color: #fcd34d; border: 1px solid rgba(245,158,11,.4); }
  .cl-badge.ops { background: rgba(168,85,247,.16); color: #d8b4fe; border: 1px solid rgba(168,85,247,.4); }
  .cl-files { font-size: 11px; color: var(--text-muted); font-family: var(--font-mono); margin-top: 6px; }

  /* Gold & Silver Accumulation Pages */
  :root {
    --gold: #f59e0b;
    --gold-bright: #fbbf24;
    --gold-bg: rgba(245, 158, 11, 0.13);
    --gold-bd: rgba(245, 158, 11, 0.42);
    --silver: #cbd5e1;
    --silver-bright: #e2e8f0;
    --silver-bg: rgba(203, 213, 225, 0.12);
    --silver-bd: rgba(203, 213, 225, 0.38);
  }
  nav.tabs button[data-page="gold"].active {
    background: var(--gold-bg); color: var(--gold-bright); border-color: var(--gold-bd);
  }
  nav.tabs button[data-page="silver"].active {
    background: var(--silver-bg); color: var(--silver-bright); border-color: var(--silver-bd);
  }
  .metal-dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }
  .metal-dot.gold { background: var(--gold-bright); box-shadow: 0 0 6px rgba(251,191,36,.6); }
  .metal-dot.silver { background: var(--silver); box-shadow: 0 0 6px rgba(203,213,225,.5); }
  .metal-hero {
    border-radius: 10px; padding: 13px 16px; margin-bottom: 8px;
    border: 1px solid var(--border-bright);
    display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
  }
  .metal-hero.gold { background: linear-gradient(135deg, rgba(245,158,11,0.14), rgba(15,23,42,0.92)); border-color: var(--gold-bd); }
  .metal-hero.silver { background: linear-gradient(135deg, rgba(148,163,184,0.16), rgba(15,23,42,0.92)); border-color: var(--silver-bd); }
  .metal-hero h2 { margin: 0 0 3px; font-size: 18px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .verdict-box {
    display: flex; flex-direction: column; align-items: flex-end; gap: 4px; text-align: right; min-width: 210px;
  }
  .verdict-pill {
    font-size: 12px; font-weight: 800; padding: 4px 12px; border-radius: 99px; letter-spacing: .35px;
    display: inline-flex; align-items: center; gap: 6px;
  }
  .verdict-pill.strong-buy { background: rgba(16,185,129,0.2); color: #34d399; border: 1px solid rgba(16,185,129,0.55); }
  .verdict-pill.buy { background: var(--buy-bg); color: var(--buy); border: 1px solid var(--buy-bd); }
  .verdict-pill.neutral { background: var(--warn-bg); color: #fcd34d; border: 1px solid rgba(245,158,11,0.45); }
  .verdict-pill.wait { background: var(--sell-bg); color: #fda4af; border: 1px solid var(--sell-bd); }
  .metal-split { display: grid; grid-template-columns: 1.05fr 1fr; gap: 8px; margin-bottom: 8px; align-items: stretch; }
  .metal-prog-track {
    height: 10px; border-radius: 99px; background: var(--bg); border: 1px solid var(--border);
    overflow: hidden; margin: 6px 0 4px;
  }
  .metal-prog-fill { height: 100%; border-radius: 99px; transition: width .25s ease; }
  .metal-prog-fill.gold { background: linear-gradient(90deg, #d97706, #fbbf24); }
  .metal-prog-fill.silver { background: linear-gradient(90deg, #64748b, #e2e8f0); }
  .metal-ans-grid {
    display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 7px; margin-top: 8px;
  }
  .metal-ans-card {
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px;
  }
  .metal-ans-card .l { font-size: 9.5px; color: var(--text-muted); text-transform: uppercase; letter-spacing: .4px; }
  .metal-ans-card .v { font-size: 15px; font-weight: 800; font-family: var(--font-mono); margin-top: 2px; }
  .metal-ans-card .s { font-size: 10.5px; color: var(--text-dim); margin-top: 2px; }
  .macro-grid {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 7px;
  }
  .macro-card {
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px;
    display: flex; flex-direction: column; gap: 3px;
  }
  .macro-card.highlight { border-color: var(--gold-bd); }
  .macro-card.highlight-silver { border-color: var(--silver-bd); }
  .macro-head { display: flex; justify-content: space-between; align-items: center; gap: 6px; font-size: 10.5px; color: var(--text-dim); font-weight: 600; }
  .macro-val { font-size: 16px; font-weight: 800; font-family: var(--font-mono); }
  .macro-sub { font-size: 10px; color: var(--text-muted); display: flex; justify-content: space-between; gap: 4px; flex-wrap: wrap; }
  .imp-badge {
    font-size: 9px; font-weight: 800; padding: 1px 6px; border-radius: 99px; text-transform: uppercase; letter-spacing: .3px;
  }
  .imp-badge.tailwind, .imp-badge.bullish { background: var(--buy-bg); color: var(--buy); border: 1px solid var(--buy-bd); }
  .imp-badge.headwind, .imp-badge.bearish { background: var(--sell-bg); color: #fda4af; border: 1px solid var(--sell-bd); }
  .imp-badge.neutral, .imp-badge.mixed { background: var(--warn-bg); color: #fcd34d; border: 1px solid rgba(245,158,11,.4); }
  .factor-row {
    display: grid; grid-template-columns: 155px 1fr 120px 56px; gap: 8px; align-items: center;
    padding: 5px 0; border-bottom: 1px solid rgba(34,48,75,.5); font-size: 11.5px;
  }
  .factor-row:last-child { border-bottom: none; }
  .factor-bar-bg { height: 7px; border-radius: 99px; background: var(--bg); border: 1px solid rgba(34,48,75,.6); overflow: hidden; }
  .factor-bar-fill { height: 100%; border-radius: 99px; }
  .news-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  .news-card {
    background: var(--bg); border: 1px solid var(--border); border-left: 3px solid var(--border-bright);
    border-radius: 8px; padding: 9px 11px; display: flex; flex-direction: column; gap: 4px;
  }
  .news-card.bullish { border-left-color: var(--buy); }
  .news-card.bearish { border-left-color: var(--sell); }
  .news-card.mixed, .news-card.neutral { border-left-color: var(--warn); }
  .news-meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 10px; color: var(--text-muted); }
  .sugg-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin-bottom: 8px; }
  .sugg-card {
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 9px 11px;
  }
  .sugg-card b { display: block; font-size: 12px; margin-bottom: 3px; }
  .sugg-card div { font-size: 11.5px; color: var(--text-dim); }
  .metal-src-pill {
    font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 99px; text-transform: uppercase;
  }
  .metal-src-pill.live { background: var(--buy-bg); color: var(--buy); border: 1px solid var(--buy-bd); }
  .metal-src-pill.snap { background: var(--warn-bg); color: #fcd34d; border: 1px solid rgba(245,158,11,.4); }
  .preset-row { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 4px; }
  .gsr-zone-bar {
    position: relative; height: 14px; border-radius: 99px; overflow: hidden;
    display: flex; border: 1px solid var(--border); margin: 6px 0 4px;
  }
  .gsr-z-gold { background: rgba(245,158,11,.4); width: 35%; }
  .gsr-z-mid { background: rgba(100,116,139,.35); width: 30%; }
  .gsr-z-silver { background: rgba(16,185,129,.38); width: 35%; }
  .gsr-pin {
    position: absolute; top: -1px; bottom: -1px; width: 4px; border-radius: 2px;
    background: #fff; box-shadow: 0 0 8px #fff;
  }

  /* Pager & Modals */
  .pager {
    display: flex; align-items: center; justify-content: space-between;
    margin-top: 10px; font-size: 12px; color: var(--text-dim); flex-wrap: wrap; gap: 8px;
  }
  .pager-btns { display: flex; gap: 5px; align-items: center; }
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(0,0,0,.72);
    display: none; align-items: center; justify-content: center; z-index: 100; padding: 16px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    background: var(--surface); border: 1px solid var(--border-bright);
    border-radius: 12px; width: 100%; max-width: 580px; padding: 18px;
    box-shadow: 0 20px 60px rgba(0,0,0,.6);
  }
  .modal.modal-wide { max-width: 1520px; max-height: 92vh; display: flex; flex-direction: column; }
  .modal-wide-body { overflow: auto; flex: 1; margin-top: 8px; }
  .modal h3 { margin: 0 0 12px; font-size: 15px; }
  .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }
  .health-issue-card {
    background: var(--bg); border: 1px solid var(--border);
    border-left: 3px solid var(--warn); border-radius: 7px;
    padding: 9px 11px; margin-bottom: 8px; font-size: 12px;
  }
  .health-issue-card.error { border-left-color: var(--sell); }
  .health-issue-card.info { border-left-color: var(--accent); }
  .health-issue-fix { color: var(--buy); font-size: 11.5px; margin-top: 4px; }

  footer {
    width: 100%; max-width: 100%; margin: 0; padding: 0 14px 14px;
    font-size: 10.5px; color: var(--text-muted);
    display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px;
  }
  @media (max-width: 1200px) {
    .kpi-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .tf-strip { grid-template-columns: repeat(4, minmax(0, 1fr)); }
    .analytics-grid { grid-template-columns: 1fr 1fr; }
    .sim-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .macro-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .sugg-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  @media (max-width: 900px) {
    .insights-grid, .guide-grid, .analytics-grid, .metal-split, .news-grid { grid-template-columns: 1fr; }
    .action-chips { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .metal-ans-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .factor-row { grid-template-columns: 120px 1fr 85px 46px; }
    .verdict-box { align-items: flex-start; text-align: left; }
    .cl-timeline-wrap { padding-left: 24px; }
    .cl-timeline-wrap::before { left: 7px; }
    .cl-date-col { position: static; width: auto; text-align: left; margin-bottom: 3px; }
    .cl-dot { left: -22px; top: 22px; }
  }
  @media (max-width: 640px) {
    header.topbar { padding: 7px 10px; }
    main.container { padding: 8px 8px 18px; }
    .kpi-grid, .tf-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .action-chips { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .macro-grid, .sugg-grid, .metal-ans-grid { grid-template-columns: 1fr; }
    .kpi-val { font-size: 16px; }
    input.search { min-width: 130px; flex: 1; }
  }
</style>
</head>
<body>

<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="brand-logo">S</div>
      <div>
        <h1>Signal — NSE Multi-Timeframe Terminal</h1>
        <div class="brand-sub">Pine-compatible Diagnostics Engine &middot; Static GitHub Pages Dashboard</div>
      </div>
    </div>
    <nav class="tabs" role="tablist">
      <button data-page="screener" class="active">Live Screener</button>
      <button data-page="backtest">Backtest (6M)</button>
      <button data-page="universe">Universe <span class="tab-count" id="tab-uni-cnt">0</span></button>
      <button data-page="gold"><span class="metal-dot gold"></span>Gold</button>
      <button data-page="silver"><span class="metal-dot silver"></span>Silver</button>
      <button data-page="trades">Trade Journal <span class="tab-count" id="tab-open-cnt">0</span></button>
      <button data-page="guide">How It Works</button>
      <button data-page="changelog">Updates Journal</button>
    </nav>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <button type="button" class="health-pill ok" id="health-pill" title="Click for scan schedule, cache stats & error diagnostics">● Checking…</button>
      <div class="meta-pill" id="meta-pill"><span class="dot-live"></span><span id="meta-updated">Loading…</span></div>
    </div>
  </div>
</header>

<main class="container">
  <!-- ======================= PAGE 1: LIVE SCREENER ======================= -->
  <section id="page-screener" class="page active">
    <div class="kpi-grid" id="sc-kpis"></div>
    <div class="insights-grid" id="sc-insights"></div>

    <div class="filter-panel">
      <div class="filter-row">
        <input type="search" id="sc-search" class="search" placeholder="Search ticker, name, sector…">
        <div class="tile-group" id="sc-score-ctrl" title="Dynamically recalculate BUY/SELL/NEUTRAL & NEW transitions across ALL 7 timeframes">
          <span class="tile-lbl">Min BUY</span>
          <span class="stepper"><button type="button" id="sc-buy-dec">−</button><span class="st-val pos" id="sc-buy-val">3</span><button type="button" id="sc-buy-inc">+</button></span>
          <span class="tile-lbl" style="margin-left:8px;">Min SELL</span>
          <span class="stepper"><button type="button" id="sc-sell-dec">−</button><span class="st-val neg" id="sc-sell-val">2</span><button type="button" id="sc-sell-inc">+</button></span>
          <button type="button" class="tile" id="sc-score-reset" style="display:none;">↺ Reset 3/2</button>
          <span class="custom-tag" id="sc-score-tag" style="display:none;">CUSTOM</span>
        </div>
        <div class="spacer"></div>
        <button type="button" class="btn btn-sm" id="sc-wl-export" title="Download starred tickers as watchlist.txt for Telegram ALERT_RULE=watchlist">⬇ Watchlist</button>
        <div class="tile-group" id="sc-view-tiles"></div>
        <div class="tile-group" id="sc-size-tiles"></div>
        <span class="muted mono" id="sc-count">0 rows</span>
      </div>
      <div class="filter-row">
        <div class="tile-group" id="sc-cap-tiles"></div>
        <div class="tile-group" id="sc-tf-tiles"></div>
        <div class="tile-group" id="sc-sig-tiles"></div>
      </div>
      <div class="filter-row" style="gap:6px;">
        <span class="tile-lbl">Sector</span>
        <div class="tile-scroll" id="sc-sector-tiles"></div>
      </div>
    </div>

    <div class="table-wrap"><table id="sc-table"></table></div>
    <div class="pager" id="sc-pager"></div>
  </section>

  <!-- ======================= PAGE 2: BACKTEST (6M) ======================= -->
  <section id="page-backtest" class="page">
    <div class="kpi-grid" id="bt-kpis"></div>
    <div class="tf-strip" id="bt-tf-strip"></div>
    <div class="insight-card" id="bt-sector-chart" style="margin-bottom:8px;"></div>

    <div class="filter-panel">
      <div class="filter-row">
        <input type="search" id="bt-search" class="search" placeholder="Search ticker, name, sector…">
        <div class="tile-group">
          <span class="tile-lbl">Alloc (₹)</span>
          <input type="number" id="bt-alloc" min="100" step="500" style="width:105px" class="inline-input mono">
        </div>
        <div class="tile-group" id="bt-cost-tiles"></div>
        <div class="tile-group" id="bt-sl-tiles"></div>
        <div class="tile-group" id="bt-hold-tiles"></div>
        <div class="tile-group" id="bt-cd-tiles"></div>
        <div class="spacer"></div>
        <div class="tile-group" id="bt-size-tiles"></div>
        <span class="muted mono" id="bt-count">0 rows</span>
      </div>
      <div class="filter-row">
        <div class="tile-group" id="bt-tf-tiles"></div>
        <div class="tile-group" id="bt-cap-tiles"></div>
        <button type="button" class="tile" id="bt-edge-btn" title="Show only setups with Net P&L > 0, Win Rate >= 50%, PF >= 1.2, Trades >= 5">★ Profitable Edge</button>
      </div>
      <div class="filter-row">
        <div class="tile-group" id="bt-sort-tiles"></div>
      </div>
    </div>

    <div class="table-wrap"><table id="bt-table"></table></div>
    <div class="pager" id="bt-pager"></div>
  </section>

  <!-- ======================= PAGE 3: UNIVERSE ======================= -->
  <section id="page-universe" class="page">
    <div class="kpi-grid" id="uni-kpis"></div>

    <div class="filter-panel">
      <div class="filter-row">
        <input type="search" id="uni-search" class="search" placeholder="Search ticker, company, sector…">
        <div class="tile-group" id="uni-cap-tiles"></div>
        <div class="tile-group" id="uni-gate-tiles"></div>
        <div class="spacer"></div>
        <div class="tile-group" id="uni-size-tiles"></div>
        <span class="muted mono" id="uni-count">0 rows</span>
      </div>
      <div class="filter-row" style="gap:6px;">
        <span class="tile-lbl">Sector</span>
        <div class="tile-scroll" id="uni-sector-tiles"></div>
      </div>
    </div>

    <div class="table-wrap"><table id="uni-table"></table></div>
    <div class="pager" id="uni-pager"></div>
  </section>

  <!-- ======================= PAGE 4: TRADE JOURNAL ======================= -->
  <section id="page-trades" class="page">
    <div class="filter-panel">
      <div class="filter-row">
        <button class="btn btn-primary" id="tr-add-btn">+ Log Manual Trade</button>
        <button class="btn" id="tr-export-btn">Export JSON</button>
        <label class="btn" style="cursor:pointer;">
          Import JSON
          <input type="file" id="tr-import-file" accept=".json,application/json" style="display:none;">
        </label>
        <button class="btn btn-sell" id="tr-clear-btn">Clear All</button>
        <div class="spacer"></div>
        <input type="search" id="tr-search" class="search" placeholder="Search ticker…">
      </div>
      <div class="filter-row">
        <div class="tile-group" id="tr-status-tiles"></div>
        <div class="tile-group" id="tr-tf-tiles"></div>
      </div>
    </div>

    <div class="kpi-grid" id="tr-kpis"></div>
    <div id="tr-equity-chart"></div>

    <div class="analytics-grid">
      <div class="panel">
        <h3>Performance by Timeframe <span class="muted" style="font-weight:400">Net of charges</span></h3>
        <div class="table-wrap" style="border:none;"><table id="tr-by-tf"></table></div>
      </div>
      <div class="panel">
        <h3>Best &amp; Worst Stocks</h3>
        <div id="tr-best-worst-stock"></div>
      </div>
      <div class="panel">
        <h3>Best &amp; Worst Stock + Timeframe Combos</h3>
        <div id="tr-best-worst-combo"></div>
      </div>
    </div>

    <div class="panel">
      <h3>Detailed Trade Log <span class="muted" id="tr-log-count" style="font-weight:400">0 trades</span></h3>
      <div class="table-wrap" style="border:none;"><table id="tr-log-table"></table></div>
    </div>
  </section>

  <!-- ======================= PAGE 5: HOW IT WORKS ======================= -->
  <section id="page-guide" class="page">
    <div class="guide-hero">
      <h2>How BUY &amp; SELL Signals Are Generated</h2>
      <div class="dim" style="max-width:960px;">
        Signal is a closed-bar Python port of the TradingView Pine strategy <b>“Diagnostics – NEW (Fixed)”</b>.
        Every stock is scored independently on all <b>7 timeframes</b> (<code>30m</code>, <code>1h</code>, <code>2h</code>, <code>4h</code>, <code>1D</code>, <code>1W</code>, <code>1M</code>)
        by combining <b>5 momentum state machines</b> + <b>3 trend/strength filters</b>, then applying your BUY/SELL score thresholds and optional stop-loss protection.
      </div>
    </div>

    <!-- 1. End-to-End Pipeline SVG -->
    <div class="panel" style="margin-bottom:8px;">
      <h3>1. End-to-End Signal Pipeline</h3>
      <div class="chart-box" style="margin:0;padding:12px;">
        <svg viewBox="0 0 1120 155" preserveAspectRatio="xMidYMid meet">
          <defs>
            <marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M 0 1 L 9 5 L 0 9 z" fill="#38bdf8"/>
            </marker>
          </defs>
          <!-- Boxes -->
          <rect x="10" y="28" width="142" height="92" rx="10" fill="#152038" stroke="#33476b"/>
          <text x="81" y="54" fill="#38bdf8" font-size="11" font-weight="700" text-anchor="middle">1. OHLCV DATA</text>
          <text x="81" y="74" fill="#e2e8f0" font-size="11" text-anchor="middle">Yahoo Finance (.NS)</text>
          <text x="81" y="92" fill="#94a3b8" font-size="9.5" text-anchor="middle">30m (60d) · 1h (1y)</text>
          <text x="81" y="106" fill="#94a3b8" font-size="9.5" text-anchor="middle">1D (5y) → 2h/4h/1W/1M</text>

          <line x1="154" y1="74" x2="184" y2="74" stroke="#38bdf8" stroke-width="2" marker-end="url(#arr)"/>

          <rect x="188" y="28" width="142" height="92" rx="10" fill="#152038" stroke="#33476b"/>
          <text x="259" y="54" fill="#38bdf8" font-size="11" font-weight="700" text-anchor="middle">2. CLOSED BARS</text>
          <text x="259" y="74" fill="#e2e8f0" font-size="11" text-anchor="middle">Drop Forming Bar</text>
          <text x="259" y="92" fill="#94a3b8" font-size="9.5" text-anchor="middle">No repainting</text>
          <text x="259" y="106" fill="#94a3b8" font-size="9.5" text-anchor="middle">NSE 15:35 IST cutoff</text>

          <line x1="332" y1="74" x2="362" y2="74" stroke="#38bdf8" stroke-width="2" marker-end="url(#arr)"/>

          <rect x="366" y="16" width="170" height="116" rx="10" fill="#152038" stroke="#10b981"/>
          <text x="451" y="40" fill="#10b981" font-size="11" font-weight="700" text-anchor="middle">3. 8 INDICATORS</text>
          <text x="451" y="60" fill="#e2e8f0" font-size="10" text-anchor="middle">5 Oscillators (0 or 1 pt):</text>
          <text x="451" y="75" fill="#94a3b8" font-size="9.5" text-anchor="middle">Mom · ROC · MACD · TSI · RSI</text>
          <text x="451" y="96" fill="#e2e8f0" font-size="10" text-anchor="middle">3 Trend Filters (0 or 1 pt):</text>
          <text x="451" y="111" fill="#94a3b8" font-size="9.5" text-anchor="middle">Supertrend · EMA50/200 · ADX</text>

          <line x1="538" y1="74" x2="568" y2="74" stroke="#38bdf8" stroke-width="2" marker-end="url(#arr)"/>

          <rect x="572" y="28" width="150" height="92" rx="10" fill="#152038" stroke="#33476b"/>
          <text x="647" y="54" fill="#38bdf8" font-size="11" font-weight="700" text-anchor="middle">4. SCORE (0–5)</text>
          <text x="647" y="74" fill="#e2e8f0" font-size="11" text-anchor="middle">Cap Raw Sum at 5</text>
          <text x="647" y="92" fill="#10b981" font-size="9.5" text-anchor="middle">buy_score = min(rawB, 5)</text>
          <text x="647" y="106" fill="#f43f5e" font-size="9.5" text-anchor="middle">sell_score = min(rawS, 5)</text>

          <line x1="724" y1="74" x2="754" y2="74" stroke="#38bdf8" stroke-width="2" marker-end="url(#arr)"/>

          <rect x="758" y="22" width="166" height="104" rx="10" fill="#152038" stroke="#f59e0b"/>
          <text x="841" y="46" fill="#fcd34d" font-size="11" font-weight="700" text-anchor="middle">5. VERDICT &amp; NEW</text>
          <text x="841" y="66" fill="#10b981" font-size="9.8" text-anchor="middle">BUY: B ≥ minBuy &amp; B &gt; S</text>
          <text x="841" y="83" fill="#f43f5e" font-size="9.8" text-anchor="middle">SELL: S ≥ minSell &amp; S &gt; B</text>
          <text x="841" y="100" fill="#94a3b8" font-size="9.5" text-anchor="middle">Else: NEUTRAL (wait)</text>
          <text x="841" y="116" fill="#38bdf8" font-size="9.5" text-anchor="middle">NEW = just flipped vs prev bar</text>

          <line x1="926" y1="74" x2="956" y2="74" stroke="#38bdf8" stroke-width="2" marker-end="url(#arr)"/>

          <rect x="960" y="28" width="150" height="92" rx="10" fill="#152038" stroke="#33476b"/>
          <text x="1035" y="54" fill="#38bdf8" font-size="11" font-weight="700" text-anchor="middle">6. EXECUTION</text>
          <text x="1035" y="74" fill="#e2e8f0" font-size="10.5" text-anchor="middle">Stop-Loss + Cooldown</text>
          <text x="1035" y="92" fill="#94a3b8" font-size="9.5" text-anchor="middle">Telegram Alerts (NEW)</text>
          <text x="1035" y="106" fill="#94a3b8" font-size="9.5" text-anchor="middle">Backtest &amp; Live Table</text>
        </svg>
      </div>
    </div>

    <!-- 2. Oscillator State Machine Visual + NSE Session Timeline -->
    <div class="guide-grid">
      <div class="panel">
        <h3>2. Oscillator 4-Phase State Machine (5 Indicators)</h3>
        <div class="chart-box" style="padding:10px;">
          <svg viewBox="0 0 560 220" preserveAspectRatio="xMidYMid meet">
            <!-- Signal line (dashed) -->
            <path d="M 20 112 Q 160 118 280 110 T 540 108" fill="none" stroke="#64748b" stroke-width="2" stroke-dasharray="5 5"/>
            <text x="536" y="100" fill="#94a3b8" font-size="9.5" text-anchor="end">Signal Line (SMA/EMA)</text>
            <!-- Value wave -->
            <path d="M 20 175 C 65 182, 85 140, 128 112 C 165 86, 200 32, 240 38 C 285 46, 300 84, 345 108 C 390 132, 420 185, 465 180 C 505 176, 520 148, 540 132" fill="none" stroke="#38bdf8" stroke-width="3"/>
            <!-- Phase labels -->
            <circle cx="95" cy="140" r="5" fill="#10b981"/><text x="72" y="158" fill="#10b981" font-size="9.5" font-weight="700" text-anchor="middle">EARLY BUY</text><text x="72" y="170" fill="#94a3b8" font-size="8.5" text-anchor="middle">+1 pt (converging)</text>
            <circle cx="128" cy="112" r="6" fill="#10b981" stroke="#fff" stroke-width="1.5"/><text x="128" y="96" fill="#10b981" font-size="9.5" font-weight="700" text-anchor="middle">CROSS BUY</text><text x="128" y="84" fill="#94a3b8" font-size="8.5" text-anchor="middle">+1 pt</text>
            <circle cx="195" cy="48" r="5" fill="#10b981"/><text x="195" y="25" fill="#10b981" font-size="9.5" font-weight="700" text-anchor="middle">EXPAND BUY</text><text x="195" y="36" fill="#94a3b8" font-size="8.5" text-anchor="middle">+1 pt (gap widening)</text>
            <circle cx="275" cy="55" r="5" fill="#94a3b8"/><text x="292" y="32" fill="#cbd5e1" font-size="9.5" font-weight="700" text-anchor="middle">WEAK BUY</text><text x="292" y="43" fill="#94a3b8" font-size="8.5" text-anchor="middle">0 pts (fading)</text>
            <circle cx="315" cy="90" r="5" fill="#f43f5e"/><text x="366" y="75" fill="#f43f5e" font-size="9.5" font-weight="700" text-anchor="middle">EARLY SELL</text><text x="366" y="86" fill="#94a3b8" font-size="8.5" text-anchor="middle">+1 pt (converging)</text>
            <circle cx="345" cy="108" r="6" fill="#f43f5e" stroke="#fff" stroke-width="1.5"/><text x="345" y="132" fill="#f43f5e" font-size="9.5" font-weight="700" text-anchor="middle">CROSS SELL</text><text x="345" y="143" fill="#94a3b8" font-size="8.5" text-anchor="middle">+1 pt</text>
            <circle cx="428" cy="168" r="5" fill="#f43f5e"/><text x="428" y="196" fill="#f43f5e" font-size="9.5" font-weight="700" text-anchor="middle">EXPAND SELL</text><text x="428" y="207" fill="#94a3b8" font-size="8.5" text-anchor="middle">+1 pt (falling fast)</text>
            <circle cx="515" cy="154" r="5" fill="#94a3b8"/><text x="515" y="177" fill="#cbd5e1" font-size="9.5" font-weight="700" text-anchor="middle">WEAK SELL</text><text x="515" y="188" fill="#94a3b8" font-size="8.5" text-anchor="middle">0 pts</text>
          </svg>
        </div>
        <div class="dim" style="font-size:11.5px;">
          <b>Why WEAK gives 0 points:</b> Once a trend is still above its signal line but losing slope or narrowing its gap, it stops awarding bullish points — preventing late entries at tops while warning early exits.
        </div>
      </div>

      <div class="panel">
        <h3>3. Interactive Score &amp; Verdict Simulator</h3>
        <div class="muted" style="font-size:11.5px;margin-bottom:8px;">Click any indicator to cycle <b class="pos">BUY</b> → <b>NONE</b> → <b class="neg">SELL</b> and test how thresholds affect the call.</div>
        <div class="sim-grid" id="guide-sim-inds"></div>
        <div style="display:flex;flex-wrap:wrap;align-items:center;gap:14px;margin-top:12px;padding:10px;background:var(--bg);border:1px solid var(--border);border-radius:8px;">
          <div>
            <div class="tile-lbl">Min BUY Threshold: <b class="pos mono" id="gsim-mb-lbl">3</b></div>
            <input type="range" id="gsim-mb" min="1" max="5" value="3">
          </div>
          <div>
            <div class="tile-lbl">Min SELL Threshold: <b class="neg mono" id="gsim-ms-lbl">2</b></div>
            <input type="range" id="gsim-ms" min="1" max="5" value="2">
          </div>
          <div class="spacer"></div>
          <div id="guide-sim-out" style="text-align:right;"></div>
        </div>
        <div style="margin-top:14px;">
          <div class="tile-lbl" style="margin-bottom:4px;">NSE Session-Aligned Candle Resampling (IST)</div>
          <div class="muted" style="font-size:11px;"><b>2h candles</b> (merges final 15m close bar cleanly — no stub candle):</div>
          <div class="session-bar">
            <div class="sess-blk"><b>Bar 1</b><br><span class="muted">09:15 – 11:15</span></div>
            <div class="sess-blk"><b>Bar 2</b><br><span class="muted">11:15 – 13:15</span></div>
            <div class="sess-blk"><b>Bar 3</b><br><span class="muted">13:15 – 15:30</span></div>
          </div>
          <div class="muted" style="font-size:11px;margin-top:6px;"><b>4h candles</b>:</div>
          <div class="session-bar h4">
            <div class="sess-blk"><b>Bar 1</b><br><span class="muted">09:15 – 13:15</span></div>
            <div class="sess-blk"><b>Bar 2</b><br><span class="muted">13:15 – 15:30</span></div>
          </div>
        </div>
      </div>
    </div>

    <!-- 4. Complete 8-Indicator Basis Table -->
    <div class="panel" style="margin-bottom:8px;">
      <h3>4. All 8 Indicators — Exact Basis &amp; Scoring Rules</h3>
      <div class="table-wrap" style="border:none;">
        <table class="ind-grid-table">
          <thead>
            <tr>
              <th class="left">Indicator</th>
              <th class="left">Type &amp; Parameters</th>
              <th>Points</th>
              <th class="left">BUY (+1 pt) Basis</th>
              <th class="left">SELL (+1 pt) Basis</th>
              <th class="left">Neutral / 0 pts</th>
            </tr>
          </thead>
          <tbody>
            <tr><td class="left"><b>Momentum</b></td><td class="left dim">State · Close − Close[10] vs SMA(10)</td><td class="mono">0 / 1</td><td class="left pos">CROSS, EXPAND, or EARLY BUY</td><td class="left neg">CROSS, EXPAND, or EARLY SELL</td><td class="left muted">WEAK_BUY / WEAK_SELL / NONE</td></tr>
            <tr><td class="left"><b>ROC</b></td><td class="left dim">State · 100×(C−C[9])/C[9] vs SMA(10)</td><td class="mono">0 / 1</td><td class="left pos">CROSS, EXPAND, or EARLY BUY</td><td class="left neg">CROSS, EXPAND, or EARLY SELL</td><td class="left muted">WEAK_BUY / WEAK_SELL / NONE</td></tr>
            <tr><td class="left"><b>MACD</b></td><td class="left dim">State · EMA(12)−EMA(26) vs EMA(9)</td><td class="mono">0 / 1</td><td class="left pos">CROSS, EXPAND, or EARLY BUY</td><td class="left neg">CROSS, EXPAND, or EARLY SELL</td><td class="left muted">WEAK_BUY / WEAK_SELL / NONE</td></tr>
            <tr><td class="left"><b>TSI</b></td><td class="left dim">State · Double-EMA(25,13) vs EMA(13)</td><td class="mono">0 / 1</td><td class="left pos">CROSS, EXPAND, or EARLY BUY</td><td class="left neg">CROSS, EXPAND, or EARLY SELL</td><td class="left muted">WEAK_BUY / WEAK_SELL / NONE</td></tr>
            <tr><td class="left"><b>RSI</b></td><td class="left dim">State · Wilder RSI(14) vs EMA(14)</td><td class="mono">0 / 1</td><td class="left pos">CROSS, EXPAND, or EARLY BUY</td><td class="left neg">CROSS, EXPAND, or EARLY SELL</td><td class="left muted">WEAK_BUY / WEAK_SELL / NONE</td></tr>
            <tr><td class="left"><b>Supertrend</b></td><td class="left dim">Trend · Factor 3.0, ATR(10)</td><td class="mono">0 / 1</td><td class="left pos">Price above lower band (direction &lt; 0)</td><td class="left neg">Price below upper band (direction &gt; 0)</td><td class="left muted">—</td></tr>
            <tr><td class="left"><b>EMA50/200</b></td><td class="left dim">Trend · EMA(50) &amp; EMA(200)</td><td class="mono">0 / 1</td><td class="left pos">Close &gt; EMA50 &gt; EMA200 (uptrend stack)</td><td class="left neg">Close &lt; EMA50 &lt; EMA200 (downtrend stack)</td><td class="left muted">Tangled / transitioning</td></tr>
            <tr><td class="left"><b>ADX</b></td><td class="left dim">Strength · DMI/ADX(14), min 20</td><td class="mono">0 / 1</td><td class="left pos">ADX ≥ 20 AND DI+ &gt; DI−</td><td class="left neg">ADX ≥ 20 AND DI− &gt; DI+</td><td class="left muted">ADX &lt; 20 (choppy/sideways)</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 5. Stop-Loss & Anti-Whipsaw Rules -->
    <div class="panel">
      <h3>5. Stop-Loss &amp; Anti-Whipsaw Protection</h3>
      <div class="guide-grid" style="margin:0;">
        <div class="chart-box" style="margin:0;">
          <b class="warn">Why Pure Signal Exits Can Bleed</b>
          <div class="dim" style="font-size:12px;margin-top:4px;">
            Without stop-loss or cooldown controls, sideways markets trigger rapid <code>BUY → SELL → BUY</code> flips (e.g. 100+ trades on <code>30m</code>/<code>1h</code>). Losses compound mechanically even when only a few bars moved sideways.
          </div>
        </div>
        <div class="chart-box" style="margin:0;">
          <b class="pos">How Signal Applies Stop-Loss</b>
          <div class="dim" style="font-size:12px;margin-top:4px;">
            <b>• Fixed SL %:</b> Caps max loss per trade below entry (overrides Min Hold).<br>
            <b>• Trailing SL % (Python <code>TRAILING_SL_PCT</code>):</b> Follows highest close to lock profits.<br>
            <b>• Min Hold Bars:</b> Ignores noisy <code>SELL</code> flips right after entry.<br>
            <b>• Cooldown Bars:</b> Blocks immediate whipsaw re-entry right after a stop-out.
          </div>
        </div>
      </div>
    </div>
  </section>
  <!-- ======================= PAGE 6: GOLD ACCUMULATION ======================= -->
  <section id="page-gold" class="page">
    <div id="metal-root-gold"></div>
  </section>

  <!-- ======================= PAGE 7: SILVER ACCUMULATION ======================= -->
  <section id="page-silver" class="page">
    <div id="metal-root-silver"></div>
  </section>

  <!-- ======================= PAGE 8: UPDATES JOURNAL (HARDCODED TIMELINE) ======================= -->
  <section id="page-changelog" class="page">
    <div class="guide-hero">
      <h2>Repository Updates Timeline</h2>
      <div class="dim" style="max-width:920px;">
        Read-only chronological timeline of changes made directly to the <b>Signal</b> repository. Every update committed here is recorded in chronological order.
      </div>
    </div>

    <div class="panel">
      <div class="cl-timeline-wrap" id="cl-timeline"></div>
    </div>
  </section>
</main>

<!-- Manual / Edit Trade Modal -->
<div class="modal-backdrop" id="trade-modal">
  <div class="modal">
    <h3 id="modal-title">Log Trade</h3>
    <form id="modal-form">
      <input type="hidden" id="m-id">
      <div class="trade-form-grid" style="grid-template-columns: repeat(2, 1fr);">
        <div class="field"><label>Ticker (.NS)</label><input id="m-ticker" list="ticker-datalist" required placeholder="e.g. BEL.NS"></div>
        <div class="field"><label>Timeframe Respected</label><select id="m-tf"></select></div>
        <div class="field"><label>Entry Signal / Side</label>
          <select id="m-side"><option value="BUY">BUY (Long)</option><option value="SELL">SELL (Short)</option></select>
        </div>
        <div class="field"><label>Entry Date</label><input type="date" id="m-edate"></div>
        <div class="field"><label>Entry Price (₹)</label><input type="number" step="0.01" min="0.01" id="m-eprice" required></div>
        <div class="field"><label>Quantity</label><input type="number" step="1" min="1" id="m-qty" required></div>
        <div class="field"><label>Stop Loss Price (₹)</label><input type="number" step="0.01" min="0" id="m-sl" placeholder="Optional"></div>
        <div class="field"><label>Target Price (₹)</label><input type="number" step="0.01" min="0" id="m-tgt" placeholder="Optional"></div>
        <div class="field" style="grid-column: span 2;">
          <label class="trade-toggle"><input type="checkbox" id="m-exited"> Exit Signal Executed / Position Closed</label>
        </div>
        <div class="field m-exit-field"><label>Exit Signal</label>
          <select id="m-xsig"><option value="SELL">SELL</option><option value="SL">STOP LOSS</option><option value="TARGET">TARGET</option><option value="BUY">BUY</option><option value="MANUAL">MANUAL</option></select>
        </div>
        <div class="field m-exit-field"><label>Exit Date</label><input type="date" id="m-xdate"></div>
        <div class="field m-exit-field"><label>Exit Price (₹)</label><input type="number" step="0.01" min="0" id="m-xprice"></div>
        <div class="field"><label>Charges / Fees (₹)</label><input type="number" step="0.01" min="0" id="m-charges" value="0"></div>
        <div class="field" style="grid-column: span 2;"><label>Notes</label><input id="m-notes" placeholder="Optional setup notes…"></div>
      </div>
      <div class="modal-actions">
        <button type="button" class="btn" id="m-cancel">Cancel</button>
        <button type="submit" class="btn btn-primary">Save Trade</button>
      </div>
    </form>
  </div>
</div>

<!-- Backtest Full-Screen Trade Modal -->
<div class="modal-backdrop" id="bt-trades-modal">
  <div class="modal modal-wide">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
      <h3 id="bt-modal-title" style="margin:0;">Backtest Trade Log</h3>
      <button type="button" class="btn btn-sm" id="bt-modal-close">✕ Close</button>
    </div>
    <div class="modal-wide-body" id="bt-modal-body"></div>
  </div>
</div>

<!-- Health Diagnostics Modal -->
<div class="modal-backdrop" id="health-modal">
  <div class="modal modal-wide" style="max-width:960px;">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
      <h3 style="margin:0;">System Health, Fetch Schedule &amp; Error Diagnostics</h3>
      <div style="display:flex;gap:6px;">
        <button type="button" class="btn btn-sm btn-primary" id="health-copy-btn">Copy Report</button>
        <button type="button" class="btn btn-sm" id="health-modal-close">✕ Close</button>
      </div>
    </div>
    <div class="modal-wide-body" id="health-modal-body"></div>
  </div>
</div>
<datalist id="ticker-datalist"></datalist>

<footer>
  <span>Data via Yahoo Finance (.NS). Closed-bar multi-timeframe Diagnostics – NEW engine. For information only, not financial advice.</span>
  <span id="footer-failed"></span>
</footer>

<script>
window.__SIGNAL_DATA__ = __SIGNAL_DATA_JSON__;
</script>
<script>
(() => {
  "use strict";
  const D = window.__SIGNAL_DATA__ || { meta: {}, screener: [], backtest: {}, universe: [] };
  const META = D.meta || {};
  const TFS = META.timeframes || [];
  const TF_IDS = TFS.map(t => t.id);
  const IND_NAMES = META.ind_names || ["Momentum","ROC","MACD","TSI","RSI","Supertrend","EMA50/200","ADX"];
  const IND_LABELS = META.ind_labels || [];
  const IND_REASONS = META.ind_reasons || [];
  const DEF_MIN_BUY = META.min_buy || 3;
  const DEF_MIN_SELL = META.min_sell || 2;

  const LS_TRADES = "signal_trades_v1";
  const LS_ALLOC = "signal_bt_alloc_v1";
  const LS_PREFS = "signal_ui_prefs_v1";
  const LS_SCORE = "signal_score_cfg_v1";
  const LS_BTSL = "signal_bt_sl_v1";
  const LS_WL = "signal_watchlist_v1";
  const LS_METALS = "signal_metals_v1";

  const LIVE_MAP = new Map();
  for (const r of (D.screener || [])) LIVE_MAP.set(r.t, r);
  const UNI_MAP = new Map();
  for (const u of (D.universe || [])) UNI_MAP.set(u.t, u);

  const BT_TRADE_CACHE = new Map();
  const BT_TRADE_LOADING = new Set();
  const BT_TRADE_ERR = new Map();
  const BT_SUMMARY_STATE = { status: "idle", err: "" };

  const ALL_SECTORS = [...new Set([
    ...(D.universe || []).map(u => u.sec),
    ...(D.screener || []).map(r => r.sec),
  ].filter(Boolean))].sort();

  const state = {
    page: "screener",
    trades: loadTrades(),
    alloc: loadAlloc(),
    prefs: loadPrefs(),
    scoreCfg: loadScoreCfg(),
    btSl: loadBtSl(),
    watchlist: loadWatchlist(),
    metalsCfg: loadMetalsCfg(),
    metalsNewsCat: { gold: "All", silver: "All" },
    metalsMounted: { gold: false, silver: false },
    expandedSc: new Set(),
    expandedBt: new Set(),
    selectedBtTf: {},
    btTradeUi: {},
    btModal: null,
    sc: { page: 1, sort: "sig", dir: "a", sector: "", cap: "", sig: "", size: 50 },
    bt: { page: 1, tf: "BEST", sort: "net_desc", sector: "", cap: "", size: 50, edgeOnly: false },
    uni: { page: 1, sort: "sc", dir: "d", sector: "", cap: "", gate: "", size: 50 },
    tr: { status: "", tf: "" },
    guideSim: { inds: ["B","B","B","N","N","B","N","B"], mb: 3, ms: 2 },
  };

  // ---------------- Storage Helpers ----------------
  function loadTrades() {
    try { const raw = JSON.parse(localStorage.getItem(LS_TRADES) || "[]"); return Array.isArray(raw) ? raw : []; } catch { return []; }
  }
  function saveTrades() { localStorage.setItem(LS_TRADES, JSON.stringify(state.trades)); updateTabCounts(); }
  function loadAlloc() {
    const v = parseFloat(localStorage.getItem(LS_ALLOC) || "");
    return (!isNaN(v) && v > 0) ? v : (META.default_alloc || 10000);
  }
  function saveAlloc(v) { state.alloc = v > 0 ? v : 10000; localStorage.setItem(LS_ALLOC, String(state.alloc)); }
  function loadPrefs() {
    try { const p = JSON.parse(localStorage.getItem(LS_PREFS) || "{}"); return { focusTf: p.focusTf || "1D", viewMode: p.viewMode || "matrix" }; }
    catch { return { focusTf: "1D", viewMode: "matrix" }; }
  }
  function savePrefs() { localStorage.setItem(LS_PREFS, JSON.stringify(state.prefs)); }
  function loadScoreCfg() {
    try {
      const p = JSON.parse(localStorage.getItem(LS_SCORE) || "{}");
      return {
        minBuy: Math.min(5, Math.max(1, parseInt(p.minBuy, 10) || DEF_MIN_BUY)),
        minSell: Math.min(5, Math.max(1, parseInt(p.minSell, 10) || DEF_MIN_SELL)),
      };
    } catch { return { minBuy: DEF_MIN_BUY, minSell: DEF_MIN_SELL }; }
  }
  function saveScoreCfg() { localStorage.setItem(LS_SCORE, JSON.stringify(state.scoreCfg)); }
  function loadBtSl() {
    try {
      const p = JSON.parse(localStorage.getItem(LS_BTSL) || "{}");
      return {
        fixedSl: Number(p.fixedSl) || 0,
        minHold: parseInt(p.minHold, 10) || 0,
        cooldown: parseInt(p.cooldown, 10) || 0,
        costPct: p.costPct != null ? (Number(p.costPct) || 0) : (Number(META.cost_pct) || 0),
      };
    } catch { return { fixedSl: 0, minHold: 0, cooldown: 0, costPct: 0 }; }
  }
  function saveBtSl() { localStorage.setItem(LS_BTSL, JSON.stringify(state.btSl)); }
  function loadWatchlist() {
    try { const a = JSON.parse(localStorage.getItem(LS_WL) || "[]"); return new Set(Array.isArray(a) ? a : []); } catch { return new Set(); }
  }
  function saveWatchlist() { localStorage.setItem(LS_WL, JSON.stringify([...state.watchlist].sort())); }
  function defaultMetalsCfg() {
    return {
      gold: { targetG: 1000, currentG: 0, avgPrice: "", sipInr: 25000, priceMode: "landed", customRate: "", dutyPct: 15, gstPct: 3 },
      silver: { targetG: 1000, currentG: 0, avgPrice: "", sipInr: 10000, priceMode: "landed", customRate: "", dutyPct: 15, gstPct: 3 },
    };
  }
  function loadMetalsCfg() {
    const def = defaultMetalsCfg();
    try {
      const p = JSON.parse(localStorage.getItem(LS_METALS) || "{}");
      return { gold: { ...def.gold, ...(p.gold || {}) }, silver: { ...def.silver, ...(p.silver || {}) } };
    } catch { return def; }
  }
  function saveMetalsCfg() { localStorage.setItem(LS_METALS, JSON.stringify(state.metalsCfg)); }

  // ---------------- Dynamic Signal Threshold Evaluator ----------------
  function scoreToSig(bs, ss) {
    const mb = state.scoreCfg.minBuy, ms = state.scoreCfg.minSell;
    if (bs >= mb && bs > ss) return "B";
    if (ss >= ms && ss > bs) return "S";
    return "N";
  }
  function evalTf(tfObj) {
    if (!tfObj) return null;
    const isDefault = state.scoreCfg.minBuy === DEF_MIN_BUY && state.scoreCfg.minSell === DEF_MIN_SELL;
    if (isDefault) return tfObj;
    const hist = (tfObj.h || []).map(h => [scoreToSig(h[1] ?? 0, h[2] ?? 0), h[1] ?? 0, h[2] ?? 0, h[3] || ""]);
    const s = scoreToSig(tfObj.bs ?? 0, tfObj.ss ?? 0);
    const prevS = hist.length > 1 ? hist[1][0] : s;
    const ns = (s === "B" && prevS !== "B") ? "B" : (s === "S" && prevS !== "S") ? "S" : "";
    return { ...tfObj, s, ns, h: hist };
  }

  // ---------------- Formatting Helpers ----------------
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
  const num = (v, d = 2) => (v == null || isNaN(v)) ? "—" : Number(v).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
  const inr = (v, showSign = false) => {
    if (v == null || isNaN(v)) return "—";
    const s = Math.abs(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const sign = v < 0 ? "-" : (showSign && v > 0 ? "+" : "");
    return sign + "₹" + s;
  };
  const pct = (v, d = 2, showSign = true) => (v == null || isNaN(v)) ? "—" : ((showSign && v > 0) ? "+" : "") + Number(v).toFixed(d) + "%";
  const pctRaw = (v, d = 1) => (v == null || isNaN(v)) ? "—" : (Number(v) * 100).toFixed(d) + "%";
  const clsPnL = v => (v == null || isNaN(v) || v === 0) ? "dim" : (v > 0 ? "pos" : "neg");
  const todayStr = () => new Date().toISOString().slice(0, 10);
  const sigText = c => c === "B" ? "BUY" : c === "S" ? "SELL" : c === "N" ? "NEUTRAL" : "—";
  const sigClass = c => c === "B" ? "sig-B" : c === "S" ? "sig-S" : c === "N" ? "sig-N" : "sig-X";
  const indStateClass = lbl => !lbl ? "dim" : lbl.startsWith("BUY") ? "pos" : lbl.startsWith("SELL") ? "neg" : "dim";

  function liveClose(ticker) {
    const r = LIVE_MAP.get(ticker);
    if (!r) { const u = UNI_MAP.get(ticker); return u ? u.c : null; }
    if (r.c != null) return r.c;
    for (const id of ["1D","1h","2h","4h","30m","1W","1M"]) { if (r.tf && r.tf[id] && r.tf[id].c != null) return r.tf[id].c; }
    return null;
  }

  function calcTrade(tr) {
    const entry = Number(tr.entryPrice) || 0;
    const qty = Number(tr.qty) || 0;
    const charges = Number(tr.charges) || 0;
    const sl = tr.stopLoss != null && tr.stopLoss !== "" && Number(tr.stopLoss) > 0 ? Number(tr.stopLoss) : null;
    const tgt = tr.targetPrice != null && tr.targetPrice !== "" && Number(tr.targetPrice) > 0 ? Number(tr.targetPrice) : null;
    const sideMult = tr.side === "SELL" ? -1 : 1;
    const invested = entry * qty;
    const isClosed = !!tr.isExited;
    const refPrice = isClosed
      ? (tr.exitPrice != null && tr.exitPrice !== "" ? Number(tr.exitPrice) : entry)
      : (liveClose(tr.ticker) ?? entry);
    const gross = (refPrice - entry) * qty * sideMult;
    const net = gross - charges;
    const netPct = invested > 0 ? (net / invested) * 100 : 0;
    const riskInr = sl != null ? Math.max(0, (entry - sl) * sideMult * qty) : null;
    const slHit = !isClosed && sl != null && (sideMult === 1 ? refPrice <= sl : refPrice >= sl);
    const tgtHit = !isClosed && tgt != null && (sideMult === 1 ? refPrice >= tgt : refPrice <= tgt);
    return { entry, qty, charges, sl, tgt, invested, isClosed, refPrice, gross, net, netPct, riskInr, slHit, tgtHit };
  }
  const tradesForTicker = tk => state.trades.filter(t => t.ticker === tk);
  const activeTradeForTicker = tk => { const l = tradesForTicker(tk); return l.find(t => !t.isExited) || l[l.length - 1] || null; };

  function portfolioStats(list) {
    let realized = 0, unrealized = 0, totalCharges = 0, openCount = 0, closedCount = 0, wins = 0, openInvested = 0, grossWin = 0, grossLoss = 0;
    for (const tr of list) {
      const c = calcTrade(tr);
      totalCharges += c.charges;
      if (c.isClosed) {
        closedCount++; realized += c.net;
        if (c.net > 0) { wins++; grossWin += c.net; } else if (c.net < 0) { grossLoss += Math.abs(c.net); }
      } else { openCount++; unrealized += c.net; openInvested += c.invested; }
    }
    return {
      total: list.length, openCount, closedCount, wins, realized, unrealized,
      overall: realized + unrealized,
      wr: closedCount > 0 ? (wins / closedCount) * 100 : null,
      pf: grossLoss > 0 ? (grossWin / grossLoss) : (grossWin > 0 ? Infinity : null),
      totalCharges, openInvested,
    };
  }

  function newTradeObj(ticker, tf, entryPrice) {
    const ep = Number(entryPrice) || liveClose(ticker) || 100;
    const qty = Math.max(1, Math.floor(state.alloc / ep));
    const slPct = state.btSl.fixedSl > 0 ? state.btSl.fixedSl : 0;
    const slPrice = slPct > 0 ? Number((ep * (1 - slPct / 100)).toFixed(2)) : null;
    const nowIso = new Date().toISOString();
    return {
      id: "tr_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6),
      ticker, tf: (tf && tf !== "BEST") ? tf : (state.prefs.focusTf !== "BEST" ? state.prefs.focusTf : "1D"),
      side: "BUY", entrySignal: "BUY", entryPrice: Number(ep.toFixed(2)), entryDate: todayStr(),
      qty, stopLoss: slPrice, targetPrice: null,
      isExited: false, exitSignal: "SELL", exitPrice: null, exitDate: "",
      charges: 0, notes: "", createdAt: nowIso, updatedAt: nowIso,
    };
  }

  function pagerHtml(total, page, size, idPrefix) {
    const pages = Math.max(1, Math.ceil(total / size));
    const p = Math.min(Math.max(1, page), pages);
    const start = total === 0 ? 0 : (p - 1) * size + 1;
    const end = Math.min(total, p * size);
    return `<span>Showing <b class="mono">${start}–${end}</b> of <b class="mono">${total}</b></span>
      <div class="pager-btns">
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="1" ${p <= 1 ? "disabled" : ""}>«</button>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${p - 1}" ${p <= 1 ? "disabled" : ""}>‹ Prev</button>
        <span class="mono" style="padding:0 6px;">${p} / ${pages}</span>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${p + 1}" ${p >= pages ? "disabled" : ""}>Next ›</button>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${pages}" ${p >= pages ? "disabled" : ""}>»</button>
      </div>`;
  }

  function renderTileGroup(elId, label, items, activeVal, dataAttr) {
    const el = document.getElementById(elId);
    if (!el) return;
    el.innerHTML = (label ? `<span class="tile-lbl">${esc(label)}</span>` : "") + items.map(it => {
      const isAct = String(activeVal) === String(it.v);
      const cls = `tile${isAct ? " active" : ""}${it.cls ? " " + it.cls : ""}`;
      const cnt = it.c != null ? `<span class="tc">${it.c}</span>` : "";
      return `<button type="button" class="${cls}" ${dataAttr}="${esc(it.v)}"${it.tip ? ` title="${esc(it.tip)}"` : ""}>${esc(it.l)}${cnt}</button>`;
    }).join("");
  }

  function updateTabCounts() {
    document.getElementById("tab-uni-cnt").textContent = (D.universe || []).length;
    document.getElementById("tab-open-cnt").textContent = state.trades.filter(t => !t.isExited).length;
  }

  function initSelectors() {
    document.getElementById("meta-updated").textContent = META.updated_ist
      ? `${META.updated_ist} IST · ${(D.screener || []).length} tickers`
      : `${(D.screener || []).length} tickers`;
    if (META.failed && META.failed.length) {
      document.getElementById("footer-failed").textContent = `No data (${META.failed.length}): ${META.failed.slice(0, 12).join(", ")}${META.failed.length > 12 ? "…" : ""}`;
    }
    if (!TF_IDS.includes(state.prefs.focusTf) && state.prefs.focusTf !== "BEST") state.prefs.focusTf = TF_IDS.includes("1D") ? "1D" : (TF_IDS[0] || "1D");
    document.getElementById("bt-alloc").value = state.alloc;
    document.getElementById("m-tf").innerHTML = TFS.map(t => `<option value="${t.id}">${t.label}</option>`).join("");
    const allTk = [...new Set([...(D.screener || []).map(r => r.t), ...(D.universe || []).map(u => u.t)])].sort();
    document.getElementById("ticker-datalist").innerHTML = allTk.map(t => `<option value="${esc(t)}"></option>`).join("");
    updateTabCounts();
  }

  // ---------------- Routing ----------------
  function switchPage(page) {
    if (!["screener","backtest","universe","gold","silver","trades","guide","changelog"].includes(page)) page = "screener";
    state.page = page;
    document.querySelectorAll("nav.tabs button").forEach(b => b.classList.toggle("active", b.dataset.page === page));
    document.querySelectorAll("section.page").forEach(s => s.classList.toggle("active", s.id === "page-" + page));
    try { history.replaceState(null, "", "#" + page); } catch {}
    renderActivePage();
  }
  function renderActivePage() {
    if (state.page === "screener") renderScreener();
    else if (state.page === "backtest") renderBacktest();
    else if (state.page === "universe") renderUniverse();
    else if (state.page === "gold") renderMetalPage("gold");
    else if (state.page === "silver") renderMetalPage("silver");
    else if (state.page === "trades") renderTrades();
    else if (state.page === "guide") renderGuideSim();
    else if (state.page === "changelog") renderChangelog();
  }

  // ---------------- Health Pill & Diagnostics Modal (Quiet Header Only!) ----------------
  function parseIstStr(s) {
    if (!s) return null;
    const m = String(s).match(/(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})/);
    return m ? new Date(`${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:00+05:30`) : null;
  }
  function nowIstParts() {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Kolkata", weekday: "short", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hour12: false,
    }).formatToParts(new Date());
    const map = {};
    for (const p of parts) map[p.type] = p.value;
    const mins = parseInt(map.hour, 10) * 60 + parseInt(map.minute, 10);
    const isoDate = `${map.year}-${map.month}-${map.day}`;
    const holName = (META.holidays && META.holidays[isoDate]) || "";
    const isWknd = map.weekday === "Sat" || map.weekday === "Sun";
    const isOpen = !isWknd && !holName && mins >= (9 * 60 + 15) && mins <= (15 * 60 + 45);
    return { isWknd, holName, isOpen, mins, label: holName ? `HOLIDAY (${holName})` : (isWknd ? "WEEKEND" : (isOpen ? "OPEN" : "CLOSED")) };
  }
  function fmtAge(dt) {
    if (!dt || isNaN(dt)) return "—";
    const mins = Math.max(0, Math.round((Date.now() - dt.getTime()) / 60000));
    if (mins < 60) return `${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    return hrs < 48 ? `${hrs}h ${mins % 60}m ago` : `${Math.floor(hrs / 24)}d ${hrs % 24}h ago`;
  }
  function nextScanHint() {
    const p = nowIstParts();
    if (p.isWknd) return "Mon 09:47 IST";
    if (p.mins < 9 * 60 + 47) return "Today 09:47 IST";
    if (p.mins <= 15 * 60 + 17) {
      const slot = Math.floor((p.mins - (9 * 60 + 17)) / 30) * 30 + (9 * 60 + 47);
      const next = slot <= p.mins ? slot + 30 : slot;
      if (next > 15 * 60 + 17) return "Today 15:40 IST (close)";
      return `Today ${String(Math.floor(next / 60)).padStart(2, "0")}:${String(next % 60).padStart(2, "0")} IST`;
    }
    if (p.mins < 15 * 60 + 40) return "Today 15:40 IST (close)";
    if (p.mins < 16 * 60 + 30) return "Today 16:30 IST (backtest)";
    return "Next weekday 09:47 IST";
  }
  function computeHealthReport() {
    const srv = META.health || null, btSrv = META.bt_health || null, issues = [];
    if (srv && Array.isArray(srv.issues)) for (const i of srv.issues) issues.push({ src: "scan", ...i });
    if (btSrv && Array.isArray(btSrv.issues)) for (const i of btSrv.issues) { if (!issues.some(x => x.code === i.code)) issues.push({ src: "backtest", ...i }); }
    if (!srv && META.failed && META.failed.length) {
      issues.push({ src: "scan", severity: "warn", code: "MISSING_TICKERS", title: `${META.failed.length} ticker(s) returned no data`, detail: "Missing: " + META.failed.slice(0, 12).join(", "), fix: "Verify symbol on Yahoo Finance or remove invalid ticker from universe.csv.", tickers: META.failed });
    }
    const market = nowIstParts(), scanDt = parseIstStr(META.updated_ist), btDt = parseIstStr(META.bt_updated);
    if (scanDt && market.isOpen && (Date.now() - scanDt.getTime()) / 60000 > 55) {
      issues.unshift({ src: "schedule", severity: "error", code: "SCAN_OVERDUE", title: `Live scan is ${Math.round((Date.now() - scanDt.getTime()) / 60000)}m old during NSE hours`, detail: `Last scan: ${META.updated_ist} IST.`, fix: "Open GitHub Actions → 30-Min Scan to check delayed/failed runs.", tickers: [] });
    }
    if (BT_SUMMARY_STATE.status === "error") {
      issues.push({ src: "backtest", severity: "error", code: "BT_SUMMARY_ERR", title: "Could not load bt_summary.json", detail: BT_SUMMARY_STATE.err || "Fetch failed", fix: "Run Backtest Scan workflow or open via GitHub Pages / HTTP server.", tickers: [] });
    } else if (btDt && ((Date.now() - btDt.getTime()) / 3600000) > 72) {
      issues.push({ src: "backtest", severity: "warn", code: "BT_STALE", title: `Backtest snapshot is ${fmtAge(btDt)}`, detail: `Last updated ${META.bt_updated} IST.`, fix: "Check Backtest Scan workflow (daily 16:30 IST).", tickers: [] });
    }
    const errCnt = issues.filter(i => i.severity === "error").length;
    const warnCnt = issues.filter(i => i.severity === "warn").length;
    return { status: errCnt > 0 ? "error" : (warnCnt > 0 ? "warn" : "ok"), errCnt, warnCnt, issues, market, scanDt, btDt, srv, btSrv };
  }
  function renderHealthHeader() {
    const h = computeHealthReport();
    const pill = document.getElementById("health-pill");
    pill.className = "health-pill " + h.status;
    pill.textContent = h.status === "error"
      ? `✖ ${h.errCnt} Error${h.errCnt === 1 ? "" : "s"}${h.warnCnt ? " · " + h.warnCnt + "W" : ""}`
      : (h.status === "warn" ? `▲ ${h.warnCnt} Warn${h.warnCnt === 1 ? "" : "s"}` : "● Healthy");
  }
  function openHealthModal() {
    const h = computeHealthReport();
    const fetchObj = (h.srv && h.srv.fetch) || {};
    const tfStats = (h.srv && h.srv.tf_stats) || {};
    const fetchRows = Object.keys(fetchObj).map(iv => {
      const f = fetchObj[iv];
      return `<tr><td class="left"><b>${esc(iv)}</b></td><td>${esc(f.mode || "—")}</td><td class="mono">${f.reused ?? "—"}</td><td class="mono pos">+${f.new_bars ?? 0}</td><td class="mono">${f.stale_refetched ?? 0}</td><td class="mono ${(f.chunks_failed || 0) > 0 ? "neg" : "dim"}">${f.chunks_failed ?? 0}/${f.chunks_total ?? 0}</td><td class="mono dim">${f.elapsed_s != null ? f.elapsed_s + "s" : "—"}</td><td class="left muted mono">${esc(f.delta_start || f.full_at || "—")}</td></tr>`;
    }).join("");
    const tfRows = TFS.map(tdef => {
      const st = tfStats[tdef.id];
      let ok = st ? st.ok : 0, exp = st ? st.expected : (META.total_universe || (D.universe || []).length), bar = st ? st.latest_bar : "", staleN = st ? st.stale_count : 0;
      if (!st) { const p = (D.screener || []).filter(r => r.tf && r.tf[tdef.id]); ok = p.length; bar = p.length ? (p[0].tf[tdef.id].ts || "") : ""; }
      const ratio = exp > 0 ? Math.min(100, (ok / exp) * 100) : 0;
      return `<tr><td class="left"><b>${esc(tdef.label)}</b></td><td class="mono">${ok} / ${exp}<span class="bar-bg"><span class="bar-fill" style="width:${ratio}%;background:${ratio >= 95 ? "var(--buy)" : ratio >= 80 ? "var(--warn)" : "var(--sell)"};"></span></span></td><td class="mono muted">${esc(bar || "—")}</td><td class="mono ${staleN > 0 ? "warn" : "dim"}">${staleN}</td></tr>`;
    }).join("");
    const issuesHtml = h.issues.length ? h.issues.map(i => `<div class="health-issue-card ${esc(i.severity)}">
      <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;"><b>${i.severity === "error" ? "✖ " : i.severity === "warn" ? "▲ " : "ℹ "}${esc(i.title)}</b><span class="muted" style="font-size:10px;text-transform:uppercase;">${esc(i.src)} · ${esc(i.code)}</span></div>
      <div class="dim" style="margin-top:2px;">${esc(i.detail)}</div>
      ${i.tickers && i.tickers.length ? `<div class="muted mono" style="font-size:10.5px;margin-top:3px;">Tickers: ${esc(i.tickers.slice(0, 20).join(", "))}${i.tickers.length > 20 ? "…" : ""}</div>` : ""}
      <div class="health-issue-fix">→ Fix: ${esc(i.fix)}</div></div>`).join("") : `<div class="muted" style="padding:10px 0;">All intervals, caches, and tickers look healthy.</div>`;
    document.getElementById("health-modal-body").innerHTML = `
      <div class="kpi-grid" style="margin-bottom:12px;">
        <div class="kpi"><div class="kpi-label">NSE Market</div><div class="kpi-val ${h.market.isOpen ? "pos" : "dim"}" style="font-size:16px;">${h.market.label}</div><div class="kpi-sub">Mon–Fri 09:15–15:30 IST</div></div>
        <div class="kpi"><div class="kpi-label">Last Scan</div><div class="kpi-val" style="font-size:15px;">${esc(META.updated_ist || "—")}</div><div class="kpi-sub">${fmtAge(h.scanDt)} · ${h.srv ? h.srv.elapsed_s + "s run" : "IST"}</div></div>
        <div class="kpi"><div class="kpi-label">Next Expected Scan</div><div class="kpi-val" style="font-size:14px;color:var(--accent);">${esc(nextScanHint())}</div><div class="kpi-sub">30-Min Scan (09:47–15:40 IST)</div></div>
        <div class="kpi"><div class="kpi-label">Last Backtest</div><div class="kpi-val" style="font-size:15px;">${esc(META.bt_updated || "—")}</div><div class="kpi-sub">${fmtAge(h.btDt)} · Daily 16:30 IST</div></div>
      </div>
      <div style="font-size:12px;font-weight:700;margin:8px 0 6px;">Issues &amp; Recommended Fixes (${h.issues.length})</div>${issuesHtml}
      ${fetchRows ? `<div style="font-size:12px;font-weight:700;margin:12px 0 6px;">Interval Fetch &amp; Cache Telemetry</div><div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">Interval</th><th>Mode</th><th>Reused</th><th>New Bars</th><th>Refetched</th><th>Failed Chunks</th><th>Time</th><th class="left">Delta / Seed</th></tr></thead><tbody>${fetchRows}</tbody></table></div>` : ""}
      <div style="font-size:12px;font-weight:700;margin:12px 0 6px;">Per-Timeframe Coverage</div>
      <div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">TF</th><th>Tickers Loaded</th><th>Cohort Latest Bar</th><th>Lagging</th></tr></thead><tbody>${tfRows}</tbody></table></div>`;
    document.getElementById("health-modal").classList.add("open");
  }

  // ---------------- Equity SVG (supports optional comparison baseline curve) ----------------
  function buildEquitySvg(points, startVal, height = 110, baselinePts = null) {
    if (!points || points.length < 2) return "";
    const w = 720, h = height, pad = 8;
    const allVals = [startVal, ...points.map(p => p.eq)];
    if (baselinePts && baselinePts.length >= 2) for (const b of baselinePts) allVals.push(b.eq);
    let minV = Math.min(...allVals), maxV = Math.max(...allVals);
    if (maxV === minV) { maxV += 1; minV -= 1; }
    const x = (i, len) => pad + (i / Math.max(1, len - 1)) * (w - pad * 2);
    const y = v => pad + (1 - (v - minV) / (maxV - minV)) * (h - pad * 2);
    const linePts = points.map((p, i) => `${x(i, points.length).toFixed(1)},${y(p.eq).toFixed(1)}`).join(" ");
    const baseY = y(startVal).toFixed(1);
    const lastEq = points[points.length - 1].eq;
    const strokeCol = lastEq >= startVal ? "#10b981" : "#f43f5e";
    const fillCol = lastEq >= startVal ? "rgba(16,185,129,0.16)" : "rgba(244,63,94,0.16)";
    const areaPts = `${x(0, points.length).toFixed(1)},${baseY} ${linePts} ${x(points.length - 1, points.length).toFixed(1)},${baseY}`;
    const baseLineSvg = (baselinePts && baselinePts.length >= 2)
      ? `<polyline points="${baselinePts.map((b, i) => `${x(i, baselinePts.length).toFixed(1)},${y(b.eq).toFixed(1)}`).join(" ")}" fill="none" stroke="#64748b" stroke-width="1.5" stroke-dasharray="4 3"/>`
      : "";
    const circles = points.length <= 60 ? points.map((p, i) => `<circle cx="${x(i, points.length).toFixed(1)}" cy="${y(p.eq).toFixed(1)}" r="2.2" fill="${strokeCol}"><title>${esc(p.label)}: ${inr(p.eq)}</title></circle>`).join("") : "";
    const leg = baselinePts ? ` <span class="muted">(dashed = signal-only)</span>` : "";
    return `<div class="chart-box">
      <div class="chart-head"><span>Equity Curve (start ${inr(startVal)})${leg}</span><span class="mono">Low ${inr(minV)} · High ${inr(maxV)} · End <b class="${clsPnL(lastEq - startVal)}">${inr(lastEq)}</b></span></div>
      <svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
        <line x1="${pad}" y1="${baseY}" x2="${w - pad}" y2="${baseY}" stroke="#475569" stroke-dasharray="4 4" stroke-width="1"/>
        ${baseLineSvg}
        <polygon points="${areaPts}" fill="${fillCol}"/>
        <polyline points="${linePts}" fill="none" stroke="${strokeCol}" stroke-width="2"/>
        ${circles}
      </svg>
    </div>`;
  }

  // ---------------- PAGE 1: LIVE SCREENER ----------------
  function buyConfluenceCount(r) {
    let n = 0;
    for (const id of TF_IDS) { const t = evalTf(r.tf && r.tf[id]); if (t && t.s === "B") n++; }
    return n;
  }
  function isExitWatchTicker(r) {
    return state.trades.some(tr => {
      if (tr.ticker !== r.t || tr.isExited) return false;
      const tf = evalTf(r.tf && r.tf[tr.tf || "1D"]);
      const c = calcTrade(tr);
      if (c.slHit) return true;
      if (!tf) return false;
      return tr.side === "SELL" ? tf.s === "B" : (tf.s === "S" || tf.s === "N");
    });
  }

  function focusTfForRow(r, fTf) {
    if (fTf !== "BEST") return fTf;
    const b = bestTfInfo(r);
    if (b && r.tf && r.tf[b.id]) return b.id;
    if (r.tf && r.tf["1D"]) return "1D";
    return TF_IDS.find(id => r.tf && r.tf[id]) || "1D";
  }
  const focusTfLabel = fTf => fTf === "BEST" ? "Best TF" : fTf;

  function renderScreenerKpis() {
    const ps = portfolioStats(state.trades);
    const fTf = state.prefs.focusTf;
    let buys = 0, sells = 0, newB = 0, newS = 0;
    for (const r of (D.screener || [])) {
      const rTf = focusTfForRow(r, fTf);
      const t = evalTf(r.tf && r.tf[rTf]);
      if (!t) continue;
      if (t.s === "B") buys++; if (t.s === "S") sells++;
      if (t.ns === "B") newB++; if (t.ns === "S") newS++;
    }
    const overallPct = ps.openInvested > 0 ? (ps.overall / ps.openInvested) * 100 : null;
    document.getElementById("sc-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Overall Portfolio P&amp;L</div><div class="kpi-val ${clsPnL(ps.overall)}">${inr(ps.overall, true)}</div><div class="kpi-sub">${ps.total} logged · ${overallPct != null ? pct(overallPct) + " vs open cap" : "Realized + Unrealized"}</div></div>
      <div class="kpi"><div class="kpi-label">Realized P&amp;L</div><div class="kpi-val ${clsPnL(ps.realized)}">${inr(ps.realized, true)}</div><div class="kpi-sub">${ps.closedCount} closed · Charges ${inr(ps.totalCharges)}</div></div>
      <div class="kpi"><div class="kpi-label">Unrealized P&amp;L</div><div class="kpi-val ${clsPnL(ps.unrealized)}">${inr(ps.unrealized, true)}</div><div class="kpi-sub">${ps.openCount} open · Cap ${inr(ps.openInvested)}</div></div>
      <div class="kpi"><div class="kpi-label">Win Rate</div><div class="kpi-val">${ps.wr != null ? ps.wr.toFixed(1) + "%" : "—"}</div><div class="kpi-sub">${ps.wins}/${ps.closedCount} closed winners</div></div>
      <div class="kpi"><div class="kpi-label">Open Positions</div><div class="kpi-val">${ps.openCount}</div><div class="kpi-sub">Persisted locally</div></div>
      <div class="kpi"><div class="kpi-label">Signals (${esc(focusTfLabel(fTf))} · ≥${state.scoreCfg.minBuy}/≥${state.scoreCfg.minSell})</div><div class="kpi-val"><span class="pos">${buys}</span> / <span class="neg">${sells}</span></div><div class="kpi-sub">NEW: <span class="pos">${newB} B</span> · <span class="neg">${newS} S</span></div></div>
    `;
  }

  function renderScreenerInsights() {
    const fTf = state.prefs.focusTf, all = D.screener || [], curSig = state.sc.sig;
    let newB = 0, newS = 0, conf4 = 0, qBuy = 0, exitW = 0;
    for (const r of all) {
      const t = evalTf(r.tf && r.tf[focusTfForRow(r, fTf)]);
      if (t && t.ns === "B") newB++;
      if (t && t.ns === "S") newS++;
      if (buyConfluenceCount(r) >= 4) conf4++;
      if (t && t.s === "B" && (r.sc ?? 0) >= 65 && r.g) qBuy++;
      if (isExitWatchTicker(r)) exitW++;
    }
    const chip = (val, lbl, count, cls, sub) => `<button type="button" class="action-chip ${curSig === val ? "active" : ""}" data-sc-chip="${val}">
      <span class="c-lbl">${lbl}</span><span class="c-val ${cls}">${count}</span><span class="c-sub">${sub}</span></button>`;
    const breadthRows = TFS.map(tdef => {
      let b = 0, s = 0, n = 0;
      for (const r of all) {
        const tf = evalTf(r.tf && r.tf[tdef.id]);
        if (!tf) continue;
        if (tf.s === "B") b++; else if (tf.s === "S") s++; else n++;
      }
      const tot = b + s + n || 1;
      return `<div class="breadth-row ${fTf === tdef.id ? "active" : ""}" data-sc-breadth="${tdef.id}" title="${tdef.label}: ${b} BUY · ${n} NEUTRAL · ${s} SELL — click to focus">
        <b class="mono" style="font-size:11px;">${tdef.label}</b>
        <div class="breadth-bar"><div class="breadth-seg-b" style="width:${(b/tot)*100}%"></div><div class="breadth-seg-n" style="width:${(n/tot)*100}%"></div><div class="breadth-seg-s" style="width:${(s/tot)*100}%"></div></div>
        <span class="mono" style="font-size:10.5px;text-align:right;"><span class="pos">${b}</span>/<span class="neg">${s}</span></span></div>`;
    }).join("");
    document.getElementById("sc-insights").innerHTML = `
      <div class="insight-card">
        <div class="insight-title"><span>Quick Action Insights (${esc(focusTfLabel(fTf))})</span><span class="muted" style="font-weight:400;text-transform:none;">Click to filter</span></div>
        <div class="action-chips">
          ${chip("NB", "Fresh BUY", newB, "pos", "New transition")}
          ${chip("CONF4", "Confluence ≥4/7", conf4, "pos", "Multi-TF aligned")}
          ${chip("QBUY", "Quality BUY", qBuy, "pos", "Fund≥65 & Gate")}
          ${chip("EXITW", "Exit / SL Watch", exitW, exitW ? "warn" : "dim", "Open trade alert")}
          ${chip("NS", "Fresh SELL", newS, "neg", "New breakdown")}
        </div>
      </div>
      <div class="insight-card">
        <div class="insight-title"><span>Market Breadth by Timeframe</span><span class="muted" style="font-weight:400;text-transform:none;"><span class="pos">BUY</span> / <span class="neg">SELL</span> · click to focus</span></div>
        ${breadthRows}
      </div>`;
  }

  function renderScreenerTiles() {
    const isCustom = state.scoreCfg.minBuy !== DEF_MIN_BUY || state.scoreCfg.minSell !== DEF_MIN_SELL;
    document.getElementById("sc-buy-val").textContent = state.scoreCfg.minBuy;
    document.getElementById("sc-sell-val").textContent = state.scoreCfg.minSell;
    document.getElementById("sc-score-reset").style.display = isCustom ? "inline-flex" : "none";
    document.getElementById("sc-score-tag").style.display = isCustom ? "inline-block" : "none";

    renderTileGroup("sc-cap-tiles", "Cap", [
      { v: "", l: "All" }, { v: "LARGE", l: "Large" }, { v: "MID", l: "Mid" }, { v: "SMALL", l: "Small" },
    ], state.sc.cap, "data-sc-cap");
    renderTileGroup("sc-tf-tiles", "Focus TF", [
      { v: "BEST", l: "★ Best TF", cls: "t-buy", tip: "Per-stock highest-return 6M backtest timeframe (falls back to 1D if unavailable)" },
      ...TFS.map(t => ({ v: t.id, l: t.label, tip: t.note })),
    ], state.prefs.focusTf, "data-sc-tf");
    renderTileGroup("sc-sig-tiles", "Signal", [
      { v: "", l: "All" },
      { v: "WL", l: "★ Watchlist", cls: "t-warn", c: state.watchlist.size },
      { v: "B", l: "BUY", cls: "t-buy" },
      { v: "S", l: "SELL", cls: "t-sell" },
      { v: "NB", l: "NEW BUY", cls: "t-buy" },
      { v: "NS", l: "NEW SELL", cls: "t-sell" },
      { v: "CONF4", l: "≥4/7 B", cls: "t-buy" },
      { v: "QBUY", l: "Quality B", cls: "t-buy" },
      { v: "EXITW", l: "Exit/SL", cls: "t-warn" },
      { v: "N", l: "Neutral" },
      { v: "TR", l: "My Trades" },
    ], state.sc.sig, "data-sc-sig");
    renderTileGroup("sc-view-tiles", "View", [
      { v: "matrix", l: "Multi-TF" }, { v: "indicators", l: "8 Indicators" },
    ], state.prefs.viewMode, "data-sc-view");
    renderTileGroup("sc-size-tiles", "Rows", [
      { v: 50, l: "50" }, { v: 100, l: "100" }, { v: 250, l: "250" }, { v: 9999, l: "All" },
    ], state.sc.size, "data-sc-size");
    const sCnt = new Map();
    for (const r of (D.screener || [])) if (r.sec) sCnt.set(r.sec, (sCnt.get(r.sec) || 0) + 1);
    const sItems = [{ v: "", l: "All" }, ...ALL_SECTORS.filter(s => sCnt.has(s)).map(s => ({ v: s, l: s, c: sCnt.get(s) }))];
    renderTileGroup("sc-sector-tiles", "", sItems, state.sc.sector, "data-sc-sec");
  }

  function renderScreener() {
    renderHealthHeader();
    renderScreenerKpis();
    renderScreenerInsights();
    renderScreenerTiles();

    const q = document.getElementById("sc-search").value.trim().toUpperCase();
    const { sector: sec, cap, sig: sigF, size } = state.sc;
    const fTf = state.prefs.focusTf, view = state.prefs.viewMode;

    let rows = (D.screener || []).filter(r => {
      if (q && !(r.t.toUpperCase().includes(q) || (r.n || "").toUpperCase().includes(q) || (r.sec || "").toUpperCase().includes(q))) return false;
      if (sec && r.sec !== sec) return false;
      if (cap && r.cap !== cap) return false;
      if (sigF) {
        const tf = evalTf(r.tf && r.tf[focusTfForRow(r, fTf)]);
        if (sigF === "TR") return tradesForTicker(r.t).length > 0;
        if (sigF === "WL") return state.watchlist.has(r.t);
        if (sigF === "CONF4") return buyConfluenceCount(r) >= 4;
        if (sigF === "EXITW") return isExitWatchTicker(r);
        if (sigF === "QBUY") return !!(tf && tf.s === "B" && (r.sc ?? 0) >= 65 && r.g);
        if (!tf) return false;
        if (sigF === "B" && tf.s !== "B") return false;
        if (sigF === "S" && tf.s !== "S") return false;
        if (sigF === "NB" && tf.ns !== "B") return false;
        if (sigF === "NS" && tf.ns !== "S") return false;
        if (sigF === "N" && tf.s !== "N") return false;
      }
      return true;
    });

    const sKey = state.sc.sort, dir = state.sc.dir === "d" ? -1 : 1;
    const sigRank = c => c === "B" ? 0 : c === "S" ? 1 : c === "N" ? 2 : 3;
    rows.sort((a, b) => {
      const ta = evalTf(a.tf && a.tf[focusTfForRow(a, fTf)]) || {}, tb = evalTf(b.tf && b.tf[focusTfForRow(b, fTf)]) || {};
      let x, y;
      if (sKey === "t") { x = a.t; y = b.t; }
      else if (sKey === "c") { x = a.c ?? -1; y = b.c ?? -1; }
      else if (sKey === "p") { x = ta.p ?? a.p ?? -999; y = tb.p ?? b.p ?? -999; }
      else if (sKey === "bs") { x = ta.bs ?? -1; y = tb.bs ?? -1; }
      else if (sKey === "ss") { x = ta.ss ?? -1; y = tb.ss ?? -1; }
      else if (sKey === "bc") { x = ta.bc ?? 9999; y = tb.bc ?? 9999; }
      else if (sKey === "best") { const ba = bestTfInfo(a), bb = bestTfInfo(b); x = ba ? ba.net : -1e9; y = bb ? bb.net : -1e9; }
      else if (sKey === "pnl") {
        x = tradesForTicker(a.t).length ? portfolioStats(tradesForTicker(a.t)).overall : -1e12;
        y = tradesForTicker(b.t).length ? portfolioStats(tradesForTicker(b.t)).overall : -1e12;
      } else {
        const na = ta.ns ? 0 : 1, nb = tb.ns ? 0 : 1;
        if (na !== nb) return (na - nb) * dir;
        const ra = sigRank(ta.s), rb = sigRank(tb.s);
        if (ra !== rb) return (ra - rb) * dir;
        const ma = Math.max(ta.bs ?? 0, ta.ss ?? 0), mb = Math.max(tb.bs ?? 0, tb.ss ?? 0);
        if (ma !== mb) return (mb - ma) * dir;
        return a.t.localeCompare(b.t);
      }
      return typeof x === "string" ? x.localeCompare(y) * dir : (x - y) * dir;
    });

    document.getElementById("sc-count").textContent = `${rows.length} stocks`;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    state.sc.page = Math.min(Math.max(1, state.sc.page), pages);
    const slice = rows.slice((state.sc.page - 1) * size, state.sc.page * size);
    const tbl = document.getElementById("sc-table");
    const sortArrow = k => state.sc.sort === k ? (state.sc.dir === "a" ? " ▲" : " ▼") : "";

    if (view === "indicators") {
      const indTh = IND_NAMES.map(n => `<th>${esc(n)}</th>`).join("");
      const head = `<thead><tr>
        <th class="left sticky-col sortable" data-sc-sort="t">Ticker${sortArrow("t")}</th>
        <th>Trade</th>
        <th class="right sortable" data-sc-sort="c">Close${sortArrow("c")}</th>
        <th class="right sortable" data-sc-sort="p">Chg%${sortArrow("p")}</th>
        <th class="grp-l sortable" data-sc-sort="best">Best TF${sortArrow("best")}</th>
        <th class="sortable" data-sc-sort="sig">${esc(focusTfLabel(fTf))} Signal${sortArrow("sig")}</th>
        <th class="sortable" data-sc-sort="bs">Buy${sortArrow("bs")}</th>
        <th class="sortable" data-sc-sort="ss">Sell${sortArrow("ss")}</th>
        <th class="sortable" data-sc-sort="bc">Bars${sortArrow("bc")}</th>
        <th>History (${esc(focusTfLabel(fTf))})</th>
        ${indTh}
        <th class="right sortable" data-sc-sort="pnl">Trade P&amp;L${sortArrow("pnl")}</th>
      </tr></thead>`;
      tbl.innerHTML = head + `<tbody>${slice.map(r => buildIndicatorRow(r, fTf)).join("") || `<tr><td colspan="19" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    } else {
      // ALL 7 timeframes share the EXACT same compact signal+history cell format!
      // Only Best TF and Focus TF keep their distinct layouts.
      const tfGHeads = TFS.map(t => `<th class="grp-l" title="${esc(t.note || "")}">${esc(t.label)}</th>`).join("");
      const tfSHeads = TFS.map(t => `<th class="grp-l sub-h" title="${esc((t.lookbacks || []).join(", "))}">Now / Past</th>`).join("");
      const gHead = `<tr class="group-head">
        <th colspan="4" class="sticky-col left">Stock &amp; Active Trade</th>
        <th class="grp-l" title="Best 6M backtest timeframe + current signal">Best TF</th>
        ${tfGHeads}
        <th colspan="2" class="grp-l">${esc(focusTfLabel(fTf))} Focus</th>
        <th class="grp-l">My Trade</th>
      </tr>`;
      const sHead = `<tr>
        <th class="left sticky-col sortable" data-sc-sort="t">Ticker${sortArrow("t")}</th>
        <th>Active</th>
        <th class="right sortable" data-sc-sort="c">Close${sortArrow("c")}</th>
        <th class="right sortable" data-sc-sort="p">Chg%${sortArrow("p")}</th>
        <th class="grp-l sub-h sortable" data-sc-sort="best">TF / Now${sortArrow("best")}</th>
        ${tfSHeads}
        <th class="grp-l sortable" data-sc-sort="bs">B/S${sortArrow("bs")}</th>
        <th class="sortable" data-sc-sort="bc">Age${sortArrow("bc")}</th>
        <th class="grp-l right sortable" data-sc-sort="pnl">Net P&amp;L${sortArrow("pnl")}</th>
      </tr>`;
      tbl.innerHTML = `<thead>${gHead}${sHead}</thead><tbody>${slice.map(r => buildMatrixRow(r, fTf)).join("") || `<tr><td colspan="${8 + TFS.length}" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    }
    document.getElementById("sc-pager").innerHTML = pagerHtml(rows.length, state.sc.page, size, "sc");
  }

  function bestTfInfo(r) {
    const m = (D.backtest || {})[r.t];
    if (!m) return null;
    const { bestTf, bestNet } = bestTfForTicker(m);
    if (!bestTf) return null;
    const a = m[bestTf];
    return { id: bestTf, net: bestNet, n: a[0], w: a[1], dd: a[4], wr: a[0] > 0 ? (a[1] / a[0]) * 100 : 0, tf: evalTf(r.tf && r.tf[bestTf]) };
  }
  function bestTfCell(r) {
    const b = bestTfInfo(r);
    if (!b) return `<td class="grp-l muted">—</td>`;
    const lbl = (TFS.find(t => t.id === b.id) || {}).label || b.id;
    const t = b.tf;
    const sig = t ? `<span class="sig-pill ${sigClass(t.s)}">${esc(t.s)}</span>${t.ns ? `<span class="sig-new ${t.ns === "S" ? "sell" : ""}">N</span>` : ""}` : `<span class="muted">—</span>`;
    const tip = `Best 6M TF: ${lbl} | Net ${pct(b.net, 1)} | ${b.n} tr | WR ${b.wr.toFixed(0)}% | DD ${b.dd}% — click to inspect`;
    return `<td class="grp-l" style="cursor:pointer;" data-jump-bt="${esc(r.t)}|${esc(b.id)}" title="${esc(tip)}">
      <div><span class="best-tf">${esc(lbl)}</span>${sig}</div>
      <div class="best-sub ${clsPnL(b.net)}">${pct(b.net, 1)} · ${b.wr.toFixed(0)}% W</div>
    </td>`;
  }
  function compactTfCell(rawTfObj, tfId) {
    const tfObj = evalTf(rawTfObj);
    if (!tfObj) return `<td class="grp-l muted">—</td>`;
    const hist = tfObj.h || [];
    const cur = hist[0] || [tfObj.s, tfObj.bs, tfObj.ss, tfObj.ts];
    const lbls = (TFS.find(t => t.id === tfId) || {}).lookbacks || [];
    const title = `${tfId} ${sigText(cur[0])} (B:${cur[1]} S:${cur[2]}) @ ${cur[3] || tfObj.ts}`;
    const newB = tfObj.ns ? `<span class="sig-new ${tfObj.ns === "S" ? "sell" : ""}">N</span>` : "";
    const past = hist.slice(1).map((h, i) => {
      const t = `${lbls[i+1] || ("-"+(i+1))}: ${sigText(h[0])} (B:${h[1]} S:${h[2]}) ${h[3] || ""}`;
      return `<span class="sig-mini ${sigClass(h[0])}" title="${esc(t)}">${esc(h[0] || "·")}</span>`;
    }).join("");
    return `<td class="grp-l"><div title="${esc(title)}"><span class="sig-pill ${sigClass(tfObj.s)}">${esc(tfObj.s)}</span>${newB}</div>${past ? `<div class="hist-strip">${past}</div>` : ""}</td>`;
  }
  function tickerMetaCell(r, isExp) {
    const capPill = r.cap && r.cap !== "UNCLASSIFIED" ? `<span class="cap-pill cap-${esc(r.cap)}">${esc(r.cap[0])}</span>` : "";
    const d1Bar = r.tf && r.tf["1D"] ? r.tf["1D"].ts : "";
    const cohort1d = (META.health && META.health.tf_stats && META.health.tf_stats["1D"]) ? META.health.tf_stats["1D"].latest_bar : "";
    const staleIcon = (d1Bar && cohort1d && d1Bar < cohort1d) ? `<span class="stale-dot" title="Stale 1D bar ${esc(d1Bar)} vs ${esc(cohort1d)}">⚠</span>` : "";
    const conf = buyConfluenceCount(r);
    const confPill = conf >= 4 ? `<span class="muted" style="font-size:9.5px;margin-left:3px;" title="${conf}/7 TFs aligned BUY"><b class="pos">${conf}/7</b></span>` : "";
    const isWl = state.watchlist.has(r.t);
    return `<td class="left sticky-col"><div class="tk-wrap"><button class="exp-btn" data-exp-sc="${esc(r.t)}" title="Expand indicators & trade controls">${isExp ? "▾" : "▸"}</button><button type="button" class="star-btn ${isWl ? "on" : ""}" data-wl-toggle="${esc(r.t)}" title="${isWl ? "Remove from Watchlist" : "Add to Watchlist"}">${isWl ? "★" : "☆"}</button><div><div class="tk-name">${esc(r.t)} ${capPill}${staleIcon}${confPill}</div><div class="tk-sub" title="${esc((r.n || "") + (r.sec ? " · " + r.sec : ""))}">${esc(r.sec || r.n || "")}</div></div></div></td>`;
  }
  function tradeToggleCell(r) {
    const list = tradesForTicker(r.t);
    const active = list.find(t => !t.isExited);
    const closedOnly = !active && list.length > 0;
    const slHit = active && calcTrade(active).slHit;
    return `<td><label class="trade-toggle"><span class="switch"><input type="checkbox" data-tr-toggle="${esc(r.t)}" ${active ? "checked" : ""}><span class="slider"></span></span></label>${slHit ? `<div style="margin-top:2px;"><span class="sig-pill sig-SL" style="font-size:9px;padding:0 4px;">SL HIT</span></div>` : (closedOnly ? `<div class="muted" style="font-size:9px;">${list.length} closed</div>` : "")}</td>`;
  }
  function tradePnlCell(r) {
    const list = tradesForTicker(r.t);
    if (!list.length) return `<td class="grp-l right muted">—</td>`;
    const ps = portfolioStats(list);
    return `<td class="grp-l right"><div class="mono ${clsPnL(ps.overall)}" style="font-weight:700;">${inr(ps.overall, true)}</div><div><span class="status-pill status-${ps.openCount > 0 ? "OPEN" : "CLOSED"}">${ps.openCount > 0 ? "OPEN" : "CLD"}</span></div></td>`;
  }
  function buildMatrixRow(r, fTf) {
    const isExp = state.expandedSc.has(r.t);
    const hasOpen = tradesForTicker(r.t).some(t => !t.isExited);
    const rTf = focusTfForRow(r, fTf);
    const ft = evalTf(r.tf && r.tf[rTf]);
    const chg = ft && ft.p != null ? ft.p : r.p;
    const bs = ft ? `<span class="pos">${ft.bs}</span>/<span class="neg">${ft.ss}</span>` : "—";
    const age = ft && ft.bc != null ? `${ft.bc}b` : "—";
    const fTip = fTf === "BEST" ? ` title="Resolved Best TF: ${esc(rTf)}"` : "";
    let html = `<tr class="data-row ${hasOpen ? "has-open" : ""}">
      ${tickerMetaCell(r, isExp)}${tradeToggleCell(r)}
      <td class="right mono">${num(r.c)}</td><td class="right mono ${clsPnL(chg)}">${pct(chg)}</td>
      ${bestTfCell(r)}
      ${TFS.map(t => compactTfCell(r.tf && r.tf[t.id], t.id)).join("")}
      <td class="grp-l mono"${fTip}>${bs}${fTf === "BEST" ? `<div class="muted" style="font-size:9px;">${esc(rTf)}</div>` : ""}</td><td class="mono dim">${age}</td>
      ${tradePnlCell(r)}</tr>`;
    if (isExp) html += buildScreenerDetailRow(r, 8 + TFS.length);
    return html;
  }
  function buildIndicatorRow(r, fTf) {
    const isExp = state.expandedSc.has(r.t);
    const rTf = focusTfForRow(r, fTf);
    const tf = evalTf(r.tf && r.tf[rTf]);
    const hasOpen = tradesForTicker(r.t).some(t => !t.isExited);
    const chg = tf && tf.p != null ? tf.p : r.p;
    const histBadges = tf && tf.h ? tf.h.map(h => `<span class="sig-pill ${sigClass(h[0])}" title="B:${h[1]} S:${h[2]} ${esc(h[3]||"")}">${esc(h[0]||"·")}</span>`).join(" ") : "—";
    let indCells = "";
    for (let i = 0; i < 8; i++) {
      if (!tf || !tf.i || tf.i[i] == null) indCells += `<td class="muted">—</td>`;
      else {
        const sIdx = tf.i[i];
        let lbl = IND_LABELS[sIdx] || "NONE";
        if (i === 7 && tf.adx != null) lbl += ` (${tf.adx})`;
        indCells += `<td class="${indStateClass(lbl)}" title="${esc(IND_REASONS[sIdx] || "")}" style="font-weight:600;">${esc(lbl)}</td>`;
      }
    }
    const newB = tf && tf.ns ? `<span class="sig-new ${tf.ns === "S" ? "sell" : ""}">NEW</span>` : "";
    let html = `<tr class="data-row ${hasOpen ? "has-open" : ""}">
      ${tickerMetaCell(r, isExp)}${tradeToggleCell(r)}
      <td class="right mono">${num(r.c)}</td><td class="right mono ${clsPnL(chg)}">${pct(chg)}</td>
      ${bestTfCell(r)}
      <td>${tf ? `<span class="sig-pill ${sigClass(tf.s)}">${esc(sigText(tf.s))}</span>${newB}${fTf === "BEST" ? `<div class="muted" style="font-size:9px;margin-top:1px;">${esc(rTf)}</div>` : ""}` : "—"}</td>
      <td class="mono pos">${tf ? tf.bs : "—"}</td><td class="mono neg">${tf ? tf.ss : "—"}</td>
      <td class="mono dim">${tf && tf.bc != null ? tf.bc : "—"}</td><td>${histBadges}</td>
      ${indCells}${tradePnlCell(r)}</tr>`;
    if (isExp) html += buildScreenerDetailRow(r, 19);
    return html;
  }
  function buildScreenerDetailRow(r, colspan) {
    const trList = tradesForTicker(r.t);
    const active = activeTradeForTicker(r.t);
    let tradeHtml = "";
    if (active) {
      const c = calcTrade(active);
      tradeHtml = `<div class="trade-panel" data-inline-trade="${esc(active.id)}">
        <div class="trade-panel-title">
          <span>Active / Latest Trade — ${esc(r.t)} <span class="status-pill status-${c.isClosed ? "CLOSED" : "OPEN"}">${c.isClosed ? "CLOSED" : "OPEN"}</span>${c.slHit ? ` <span class="status-pill status-SL">⚠ STOP-LOSS HIT</span>` : ""}${c.tgtHit ? ` <span class="status-pill status-OPEN" style="color:var(--buy);border-color:var(--buy-bd);">🎯 TARGET HIT</span>` : ""}</span>
          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
            <span class="mono ${clsPnL(c.net)}" style="font-size:12.5px;">${c.riskInr != null ? `Risk: <b class="warn">${inr(c.riskInr)}</b> · ` : ""}Gross: ${inr(c.gross, true)} · Charges: ${inr(c.charges)} · <b>Net: ${inr(c.net, true)} (${pct(c.netPct)})</b></span>
            <button class="btn btn-sm btn-primary" data-new-trade="${esc(r.t)}">+ Another</button>
            <button class="btn btn-sm btn-sell" data-del-trade="${esc(active.id)}">Delete</button>
          </div>
        </div>
        <div class="trade-form-grid">
          <div class="field"><label>Timeframe</label><select data-tf-id="${esc(active.id)}" data-field="tf">${TF_IDS.map(id => `<option value="${id}" ${active.tf === id ? "selected" : ""}>${id}</option>`).join("")}</select></div>
          <div class="field"><label>Entry Signal</label><select data-tf-id="${esc(active.id)}" data-field="side"><option value="BUY" ${active.side === "BUY" ? "selected" : ""}>BUY (Long)</option><option value="SELL" ${active.side === "SELL" ? "selected" : ""}>SELL (Short)</option></select></div>
          <div class="field"><label>Entry Price (₹)</label><input type="number" step="0.01" class="mono" data-tf-id="${esc(active.id)}" data-field="entryPrice" value="${esc(active.entryPrice)}"></div>
          <div class="field"><label>Quantity</label><input type="number" step="1" min="1" class="mono" data-tf-id="${esc(active.id)}" data-field="qty" value="${esc(active.qty)}"></div>
          <div class="field"><label>Capital (₹)</label><input type="number" step="100" class="mono" data-tf-id="${esc(active.id)}" data-field="_cap" value="${Math.round(c.invested)}"></div>
          <div class="field"><label>Stop Loss (₹)</label><input type="number" step="0.01" min="0" class="mono" placeholder="Optional" data-tf-id="${esc(active.id)}" data-field="stopLoss" value="${esc(active.stopLoss ?? "")}"></div>
          <div class="field"><label>Target (₹)</label><input type="number" step="0.01" min="0" class="mono" placeholder="Optional" data-tf-id="${esc(active.id)}" data-field="targetPrice" value="${esc(active.targetPrice ?? "")}"></div>
          ${c.sl != null && Math.abs(c.entry - c.sl) > 0 ? `<div class="field"><label>Risk-Sized Qty (1% of ${inr(state.alloc)})</label><input type="text" class="mono" readonly value="${Math.max(1, Math.floor((state.alloc * 0.01) / Math.abs(c.entry - c.sl)))} sh (risk ${inr(state.alloc * 0.01)})"></div>` : ""}
          <div class="field"><label>Exit Toggle</label><label class="trade-toggle" style="padding:5px 0;"><span class="switch"><input type="checkbox" data-tf-id="${esc(active.id)}" data-field="isExited" ${active.isExited ? "checked" : ""}><span class="slider"></span></span><span class="dim">${active.isExited ? "Exited" : "Open"}</span></label></div>
          ${active.isExited ? `
            <div class="field"><label>Exit Price (₹)</label><input type="number" step="0.01" class="mono" data-tf-id="${esc(active.id)}" data-field="exitPrice" value="${esc(active.exitPrice ?? r.c ?? active.entryPrice)}"></div>
            <div class="field"><label>Charges (₹)</label><input type="number" step="0.01" min="0" class="mono" data-tf-id="${esc(active.id)}" data-field="charges" value="${esc(active.charges ?? 0)}"></div>
            <div class="field"><label>Exit Date</label><input type="date" data-tf-id="${esc(active.id)}" data-field="exitDate" value="${esc(active.exitDate || todayStr())}"></div>` : `
            <div class="field"><label>Charges (₹)</label><input type="number" step="0.01" min="0" class="mono" data-tf-id="${esc(active.id)}" data-field="charges" value="${esc(active.charges ?? 0)}"></div>
            <div class="field"><label>Live Close (₹)</label><input type="text" class="mono" readonly value="${num(r.c)}"></div>`}
        </div>
        ${trList.length > 1 ? `<div class="muted" style="margin-top:6px;font-size:11px;">${trList.length} total trades logged for ${esc(r.t)}.</div>` : ""}
      </div>`;
    } else {
      tradeHtml = `<div style="margin-bottom:10px;display:flex;align-items:center;gap:10px;"><span class="dim">No active trade logged for <b>${esc(r.t)}</b>.</span><button class="btn btn-sm btn-buy" data-new-trade="${esc(r.t)}">+ Take Trade @ ₹${num(r.c)}</button></div>`;
    }
    const indHead = `<tr><th class="left">TF</th><th>Signal</th><th>B/S</th><th>Age</th>${IND_NAMES.map(n => `<th>${esc(n)}</th>`).join("")}<th>RSI</th><th class="left">Bar</th></tr>`;
    const indRows = TFS.map(tdef => {
      const tf = evalTf(r.tf && r.tf[tdef.id]);
      if (!tf) return `<tr><td class="left"><b>${tdef.label}</b></td><td colspan="13" class="muted">No data</td></tr>`;
      const cells = [];
      for (let i = 0; i < 8; i++) {
        const sIdx = tf.i && tf.i[i];
        let lbl = (sIdx != null ? IND_LABELS[sIdx] : "—") || "NONE";
        if (i === 7 && tf.adx != null) lbl += ` (${tf.adx})`;
        cells.push(`<td class="${indStateClass(lbl)}" title="${esc(sIdx != null ? (IND_REASONS[sIdx] || "") : "")}">${esc(lbl)}</td>`);
      }
      return `<tr><td class="left"><b>${tdef.label}</b></td><td><span class="sig-pill ${sigClass(tf.s)}">${esc(sigText(tf.s))}</span>${tf.ns ? `<span class="sig-new ${tf.ns === "S" ? "sell" : ""}">NEW</span>` : ""}</td><td class="mono"><span class="pos">${tf.bs}</span>/<span class="neg">${tf.ss}</span></td><td class="mono dim">${tf.bc != null ? tf.bc : "—"}</td>${cells.join("")}<td class="mono">${tf.rsi != null ? tf.rsi : "—"}</td><td class="left muted mono">${esc(tf.ts || "")}</td></tr>`;
    }).join("");
    return `<tr class="detail-row"><td colspan="${colspan}">${tradeHtml}<div class="table-wrap"><table class="ind-grid-table"><thead>${indHead}</thead><tbody>${indRows}</tbody></table></div></td></tr>`;
  }

  // ---------------- PAGE 2: BACKTEST (6M) + STOP-LOSS SIMULATOR ----------------
  function btRowFromArr(ticker, tfId, arr, bestTf, bestNet) {
    const [n, w, gp, gl, dd, origNetPct, openFlag, avgBars] = arr;
    const costPct = Number(state.btSl.costPct) || 0;
    const closedN = Math.max(0, n - (openFlag ? 1 : 0));
    const costDragPct = closedN * costPct;
    const netPct = origNetPct - costDragPct;
    const wr = n > 0 ? (w / n) * 100 : 0;
    const pf = gl > 0 ? gp / gl : (gp > 0 ? Infinity : null);
    const uni = UNI_MAP.get(ticker) || LIVE_MAP.get(ticker) || {};
    return { ticker, name: uni.n || "", sec: uni.sec || "", cap: uni.cap || "", tf: tfId, n, w, gp, gl, dd, netPct, origNetPct, costDragPct, netInr: state.alloc * (netPct / 100), wr, pf, openFlag, avgBars, bestTf, bestNet };
  }
  function bestTfForTicker(btMap) {
    const costPct = Number(state.btSl.costPct) || 0;
    let bestTf = null, bestNet = -Infinity;
    for (const id of TF_IDS) {
      const a = btMap && btMap[id]; if (!a || a[0] === 0) continue;
      const adj = a[5] - Math.max(0, a[0] - (a[6] ? 1 : 0)) * costPct;
      if (adj > bestNet) { bestNet = adj; bestTf = id; }
    }
    return { bestTf, bestNet: bestTf ? bestNet : null };
  }

  function renderBacktestTiles() {
    renderTileGroup("bt-cost-tiles", "Cost/RT", [
      { v: 0, l: "0%" }, { v: 0.1, l: "0.1%" }, { v: 0.15, l: "0.15%" }, { v: 0.2, l: "0.2%" }, { v: 0.25, l: "0.25%" }, { v: 0.35, l: "0.35%" }, { v: 0.5, l: "0.5%" },
    ], state.btSl.costPct, "data-bt-cost");
    renderTileGroup("bt-sl-tiles", "Fixed SL", [
      { v: 0, l: "Off" }, { v: 1, l: "1%" }, { v: 2, l: "2%" }, { v: 3, l: "3%" }, { v: 5, l: "5%" }, { v: 8, l: "8%" },
    ], state.btSl.fixedSl, "data-bt-sl");
    renderTileGroup("bt-hold-tiles", "Min Hold", [
      { v: 0, l: "Off" }, { v: 2, l: "2b" }, { v: 3, l: "3b" }, { v: 5, l: "5b" },
    ], state.btSl.minHold, "data-bt-hold");
    renderTileGroup("bt-cd-tiles", "Cooldown", [
      { v: 0, l: "Off" }, { v: 1, l: "1b" }, { v: 2, l: "2b" }, { v: 3, l: "3b" },
    ], state.btSl.cooldown, "data-bt-cd");
    renderTileGroup("bt-tf-tiles", "Timeframe", [
      { v: "BEST", l: "Best TF" }, { v: "ALL", l: "All TFs" }, ...TFS.map(t => ({ v: t.id, l: t.label })),
    ], state.bt.tf, "data-bt-tf");
    renderTileGroup("bt-cap-tiles", "Cap", [
      { v: "", l: "All" }, { v: "LARGE", l: "Large" }, { v: "MID", l: "Mid" }, { v: "SMALL", l: "Small" },
    ], state.bt.cap, "data-bt-cap");
    renderTileGroup("bt-sort-tiles", "Sort", [
      { v: "net_desc", l: "Net P&L ↓" }, { v: "net_asc", l: "Net P&L ↑" },
      { v: "wr_desc", l: "Win Rate ↓" }, { v: "pf_desc", l: "Profit Factor ↓" },
      { v: "dd_asc", l: "Max DD ↑" }, { v: "trades_desc", l: "Trades ↓" }, { v: "ticker_asc", l: "Ticker A–Z" },
    ], state.bt.sort, "data-bt-sort");
    renderTileGroup("bt-size-tiles", "Rows", [
      { v: 50, l: "50" }, { v: 100, l: "100" }, { v: 250, l: "250" }, { v: 9999, l: "All" },
    ], state.bt.size, "data-bt-size");
    document.getElementById("bt-edge-btn").classList.toggle("active", !!state.bt.edgeOnly);
  }

  function renderBacktest() {
    renderHealthHeader();
    renderBacktestTiles();
    const btObj = D.backtest || {}, tickers = Object.keys(btObj);
    if (!tickers.length) {
      document.getElementById("bt-kpis").innerHTML = "";
      document.getElementById("bt-tf-strip").innerHTML = "";
      document.getElementById("bt-sector-chart").innerHTML = `<div class="muted">${BT_SUMMARY_STATE.status === "loading" ? "Loading bt_summary.json…" : "No backtest summary loaded yet. Run Backtest Scan workflow."}</div>`;
      document.getElementById("bt-table").innerHTML = "";
      document.getElementById("bt-pager").innerHTML = "";
      document.getElementById("bt-count").textContent = "0 rows";
      return;
    }
    const q = document.getElementById("bt-search").value.trim().toUpperCase();
    const { sector: sec, cap, tf: tfFilter, sort: sortBy, size } = state.bt;
    const baseTickers = tickers.filter(t => {
      const u = UNI_MAP.get(t) || LIVE_MAP.get(t) || {};
      if (q && !(t.toUpperCase().includes(q) || (u.n || "").toUpperCase().includes(q) || (u.sec || "").toUpperCase().includes(q))) return false;
      if (sec && u.sec !== sec) return false;
      if (cap && u.cap !== cap) return false;
      return true;
    });
    let bestOverallTf = "—", bestOverallPnl = -Infinity;
    document.getElementById("bt-tf-strip").innerHTML = TFS.map(tdef => {
      let totN = 0, totW = 0, totGp = 0, totGl = 0, totNetPct = 0, totClosed = 0;
      for (const t of baseTickers) { const a = btObj[t] && btObj[t][tdef.id]; if (!a) continue; totN += a[0]; totW += a[1]; totGp += a[2]; totGl += a[3]; totNetPct += a[5]; totClosed += Math.max(0, a[0] - (a[6] ? 1 : 0)); }
      totNetPct -= totClosed * (Number(state.btSl.costPct) || 0);
      const totPnl = state.alloc * (totNetPct / 100), wr = totN > 0 ? (totW / totN) * 100 : 0;
      const pf = totGl > 0 ? (totGp / totGl).toFixed(2) : (totGp > 0 ? "∞" : "—");
      if (totN > 0 && totPnl > bestOverallPnl) { bestOverallPnl = totPnl; bestOverallTf = tdef.label; }
      return `<div class="tf-card ${tfFilter === tdef.id ? "active" : ""}" data-bt-card="${tdef.id}">
        <div class="tf-card-head"><span>${tdef.label}</span><span class="muted" style="font-weight:400;font-size:10px;">${tdef.id === "30m" ? "60d" : "6M"}</span></div>
        <div class="tf-card-pnl ${clsPnL(totPnl)}">${inr(totPnl, true)}</div>
        <div class="tf-card-meta"><span>WR ${wr.toFixed(1)}%</span><span>PF ${pf}</span><span>${totN} tr</span></div></div>`;
    }).join("");

    let rows = [];
    for (const t of baseTickers) {
      const m = btObj[t] || {}, { bestTf, bestNet } = bestTfForTicker(m);
      if (tfFilter === "BEST") { if (bestTf) rows.push(btRowFromArr(t, bestTf, m[bestTf], bestTf, bestNet)); }
      else if (tfFilter === "ALL") { for (const id of TF_IDS) if (m[id] && m[id][0] > 0) rows.push(btRowFromArr(t, id, m[id], bestTf, bestNet)); }
      else if (m[tfFilter]) rows.push(btRowFromArr(t, tfFilter, m[tfFilter], bestTf, bestNet));
    }
    if (state.bt.edgeOnly) rows = rows.filter(r => r.n >= 5 && r.netPct > 0 && r.wr >= 50 && (r.pf === Infinity || (r.pf ?? 0) >= 1.2));

    // Sector net P&L clickable pills
    const secMap = new Map();
    for (const r of rows) { const k = r.sec || "Other"; if (!secMap.has(k)) secMap.set(k, { sec: k, pnl: 0 }); secMap.get(k).pnl += r.netInr; }
    const secArr = [...secMap.values()].sort((a, b) => b.pnl - a.pnl);
    const secShow = secArr.length > 10 ? [...secArr.slice(0, 5), ...secArr.slice(-5)] : secArr;
    const secMax = Math.max(1, ...secShow.map(s => Math.abs(s.pnl)));
    document.getElementById("bt-sector-chart").innerHTML = `<div class="insight-title"><span>Sector Net P&amp;L (${esc(tfFilter)} · ${secArr.length} sectors)</span><span class="muted" style="font-weight:400;text-transform:none;">Click a tile to filter</span></div>
      <div class="tile-scroll"><button type="button" class="tile ${sec === "" ? "active" : ""}" data-bt-sec="">All</button>${secShow.map(s => `<button type="button" class="tile ${sec === s.sec ? "active" : ""}" data-bt-sec="${esc(s.sec)}"><span>${esc(s.sec)}</span><span class="bar-bg" style="width:36px;margin:0;"><span class="bar-fill" style="width:${Math.round(Math.abs(s.pnl)/secMax*100)}%;background:${s.pnl >= 0 ? "var(--buy)" : "var(--sell)"};"></span></span><b class="mono ${clsPnL(s.pnl)}">${inr(s.pnl, true)}</b></button>`).join("")}</div>`;

    let aggN = 0, aggW = 0, aggGp = 0, aggGl = 0, aggNetPct = 0, maxDd = 0, sumDd = 0;
    for (const r of rows) { aggN += r.n; aggW += r.w; aggGp += r.gp; aggGl += r.gl; aggNetPct += r.netPct; if (r.dd > maxDd) maxDd = r.dd; sumDd += r.dd; }
    const aggWr = aggN > 0 ? (aggW / aggN) * 100 : null;
    const aggPf = aggGl > 0 ? aggGp / aggGl : (aggGp > 0 ? Infinity : null);
    const aggNetInr = state.alloc * (aggNetPct / 100);
    document.getElementById("bt-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Total Trades</div><div class="kpi-val">${aggN.toLocaleString("en-IN")}</div><div class="kpi-sub">${rows.length} stock-TF rows</div></div>
      <div class="kpi"><div class="kpi-label">Win Rate</div><div class="kpi-val">${aggWr != null ? aggWr.toFixed(1) + "%" : "—"}</div><div class="kpi-sub">${aggW} wins / ${aggN}</div></div>
      <div class="kpi"><div class="kpi-label">Profit Factor</div><div class="kpi-val ${aggPf != null && aggPf >= 1 ? "pos" : "neg"}">${aggPf === Infinity ? "∞" : (aggPf != null ? aggPf.toFixed(2) : "—")}</div><div class="kpi-sub">Gross win / loss</div></div>
      <div class="kpi"><div class="kpi-label">Avg / Worst DD</div><div class="kpi-val neg">${(rows.length ? sumDd / rows.length : 0).toFixed(1)}%</div><div class="kpi-sub">Worst: -${maxDd.toFixed(1)}%</div></div>
      <div class="kpi"><div class="kpi-label">Aggregate Net P&amp;L</div><div class="kpi-val ${clsPnL(aggNetInr)}">${inr(aggNetInr, true)}</div><div class="kpi-sub">${pct(rows.length ? aggNetPct / rows.length : 0)} avg/row</div></div>
      <div class="kpi"><div class="kpi-label">Best Timeframe</div><div class="kpi-val pos">${esc(bestOverallTf)}</div><div class="kpi-sub">${bestOverallPnl > -Infinity ? inr(bestOverallPnl, true) : "—"}</div></div>`;

    rows.sort((a, b) => {
      switch (sortBy) {
        case "net_asc": return a.netPct - b.netPct;
        case "wr_desc": return b.wr - a.wr;
        case "pf_desc": return (b.pf === Infinity ? 1e9 : (b.pf ?? -1)) - (a.pf === Infinity ? 1e9 : (a.pf ?? -1));
        case "dd_asc": return a.dd - b.dd;
        case "trades_desc": return b.n - a.n;
        case "ticker_asc": return a.ticker.localeCompare(b.ticker);
        default: return b.netPct - a.netPct;
      }
    });
    document.getElementById("bt-count").textContent = `${rows.length} rows`;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    state.bt.page = Math.min(Math.max(1, state.bt.page), pages);
    const slice = rows.slice((state.bt.page - 1) * size, state.bt.page * size);
    const head = `<thead><tr><th class="left">Ticker</th><th class="left">Sector</th><th>Cap</th><th>TF</th><th>Trades</th><th>Win Rate</th><th>Profit Factor</th><th>Max DD%</th><th class="right">Net P&amp;L (₹)</th><th class="right">Net P&amp;L (%)</th><th>Avg Bars</th><th>Best TF</th></tr></thead>`;
    const body = slice.map(r => {
      const key = r.ticker + "|" + r.tf, isExp = state.expandedBt.has(key);
      const pfStr = r.pf === Infinity ? "∞" : (r.pf != null ? r.pf.toFixed(2) : "—");
      let html = `<tr class="data-row">
        <td class="left"><div class="tk-wrap"><button class="exp-btn" data-exp-bt="${esc(key)}">${isExp ? "▾" : "▸"}</button><div><div class="tk-name">${esc(r.ticker)}<button type="button" class="jump-link" data-jump-sc="${esc(r.ticker)}">Live ↗</button></div><div class="tk-sub">${esc(r.name)}</div></div></div></td>
        <td class="left dim">${esc(r.sec || "—")}</td>
        <td>${r.cap ? `<span class="cap-pill cap-${esc(r.cap)}">${esc(r.cap)}</span>` : "—"}</td>
        <td><b>${esc(r.tf)}</b></td>
        <td class="mono"><button class="btn btn-sm" data-open-bt-tf="${esc(r.ticker)}|${esc(r.tf)}|${esc(key)}" style="font-family:var(--font-mono);padding:2px 7px;">${r.n}</button>${r.openFlag ? ` <span class="status-pill status-OPEN">M2M</span>` : ""}</td>
        <td class="mono">${r.wr.toFixed(1)}%<span class="bar-bg"><span class="bar-fill" style="width:${Math.min(100, r.wr)}%;background:${r.wr >= 50 ? "var(--buy)" : "var(--sell)"};"></span></span></td>
        <td class="mono ${r.pf != null && r.pf >= 1 ? "pos" : "neg"}">${pfStr}</td>
        <td class="mono neg">-${r.dd.toFixed(2)}%</td>
        <td class="right mono ${clsPnL(r.netInr)}" style="font-weight:700;">${inr(r.netInr, true)}</td>
        <td class="right mono ${clsPnL(r.netPct)}">${pct(r.netPct)}</td>
        <td class="mono dim">${r.avgBars != null ? r.avgBars.toFixed(1) : "—"}</td>
        <td>${r.bestTf ? `<span class="sig-pill ${r.bestNet >= 0 ? "sig-B" : "sig-S"}">${esc(r.bestTf)} (${pct(r.bestNet, 1)})</span>` : "—"}</td></tr>`;
      if (isExp) {
        const m = btObj[r.ticker] || {}, selTf = state.selectedBtTf[key] || null;
        const subRows = TFS.map(tdef => {
          const a = m[tdef.id];
          if (!a) return `<tr><td class="left"><b>${tdef.label}</b></td><td colspan="8" class="muted">No data</td></tr>`;
          const sr = btRowFromArr(r.ticker, tdef.id, a, r.bestTf, r.bestNet), isAct = selTf === tdef.id;
          return `<tr class="bt-sub-row ${isAct ? "active-tf" : ""}" data-select-bt-tf="${esc(key)}|${esc(tdef.id)}">
            <td class="left"><b>${tdef.label}</b> ${tdef.id === "30m" ? `<span class="muted">(60d)</span>` : ""}</td>
            <td class="mono">${sr.n}${sr.openFlag ? " (M2M)" : ""}</td>
            <td class="mono">${sr.wr.toFixed(1)}%</td>
            <td class="mono">${sr.pf === Infinity ? "∞" : (sr.pf != null ? sr.pf.toFixed(2) : "—")}</td>
            <td class="mono neg">-${sr.dd.toFixed(2)}%</td>
            <td class="right mono ${clsPnL(sr.netInr)}">${inr(sr.netInr, true)}</td>
            <td class="right mono ${clsPnL(sr.netPct)}">${pct(sr.netPct)}</td>
            <td class="mono dim">${sr.avgBars.toFixed(1)}</td>
            <td>${sr.n > 0 ? `<button class="btn btn-sm ${isAct ? "btn-primary" : ""}" data-select-bt-tf="${esc(key)}|${esc(tdef.id)}">${isAct ? "Hide ▴" : `View ${sr.n} trades ▸`}</button>` : `<span class="muted">0</span>`}</td></tr>`;
        }).join("");
        const tradeLogHtml = selTf ? renderBtTradesPanel(r.ticker, selTf, false) : `<div class="muted" style="font-size:11.5px;margin-top:8px;">Click any timeframe row above to inspect every individual trade with live stop-loss simulation &amp; indicator audit.</div>`;
        html += `<tr class="detail-row"><td colspan="12"><div style="font-size:11.5px;color:var(--accent);font-weight:700;margin-bottom:6px;">All 7 Timeframes — ${esc(r.ticker)} (Alloc: ${inr(state.alloc)}/signal)</div><div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">TF</th><th>Trades</th><th>Win Rate</th><th>Profit Factor</th><th>Max DD%</th><th class="right">Net P&amp;L (₹)</th><th class="right">Net P&amp;L (%)</th><th>Avg Bars</th><th>Trade Log</th></tr></thead><tbody>${subRows}</tbody></table></div>${tradeLogHtml}</td></tr>`;
      }
      return html;
    }).join("");
    document.getElementById("bt-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="12" class="muted" style="padding:24px;">No matching backtest rows.</td></tr>`}</tbody>`;
    document.getElementById("bt-pager").innerHTML = pagerHtml(rows.length, state.bt.page, size, "bt");
    if (state.btModal) document.getElementById("bt-modal-body").innerHTML = renderBtTradesPanel(state.btModal.ticker, state.btModal.tf, true);
  }

  // ---------------- Backtest Per-Trade Drilldown & SL Simulation ----------------
  function getBtTradeUi(ticker, tf) {
    const k = `${ticker}|${tf}`;
    if (!state.btTradeUi[k]) state.btTradeUi[k] = { filter: "ALL", sort: "idx", dir: "a", size: 50, page: 1, expRows: new Set() };
    return state.btTradeUi[k];
  }
  function getCachedBtTrades(tk) { return (D.backtest_trades && D.backtest_trades[tk]) || (BT_TRADE_CACHE.has(tk) ? BT_TRADE_CACHE.get(tk) : null); }
  function ensureBtTradesLoaded(tk) {
    if (getCachedBtTrades(tk) || BT_TRADE_LOADING.has(tk)) return;
    BT_TRADE_LOADING.add(tk); BT_TRADE_ERR.delete(tk);
    const url = `${META.bt_trades_dir || "bt_trades"}/${encodeURIComponent(tk)}.json`;
    fetch(url).then(res => { if (!res.ok) throw new Error(`HTTP ${res.status} (${url})`); return res.json(); })
      .then(data => { BT_TRADE_CACHE.set(tk, data || {}); BT_TRADE_LOADING.delete(tk); if (state.page === "backtest" || state.btModal) renderBacktest(); })
      .catch(err => { BT_TRADE_LOADING.delete(tk); BT_TRADE_ERR.set(tk, err.message || String(err)); if (state.page === "backtest" || state.btModal) renderBacktest(); });
  }
  function fmtHoldDuration(inTs, outTs) {
    if (!inTs || !outTs) return "";
    const p = s => new Date(String(s).replace(" ", "T") + (String(s).length <= 10 ? "T00:00:00+05:30" : "+05:30"));
    const a = p(inTs), b = p(outTs);
    if (isNaN(a) || isNaN(b)) return "";
    const mins = Math.max(0, Math.round((b - a) / 60000));
    if (mins < 60) return `${mins}m`;
    const hrs = Math.floor(mins / 60), rm = mins % 60;
    if (hrs < 24) return rm ? `${hrs}h ${rm}m` : `${hrs}h`;
    const d = Math.floor(hrs / 24), rh = hrs % 24;
    return rh && d < 7 ? `${d}d ${rh}h` : `${d}d`;
  }
  function simulateBtTrades(rawList, alloc, slCfg) {
    const fixedSl = Number(slCfg.fixedSl) || 0;
    const minHold = parseInt(slCfg.minHold, 10) || 0;
    const cooldown = parseInt(slCfg.cooldown, 10) || 0;
    const costPct = Number(slCfg.costPct) || 0;
    const simActive = fixedSl > 0 || minHold > 0 || cooldown > 0 || costPct > 0;
    let origEq = alloc, eq = alloc, peak = alloc, stoppedOut = 0, skipped = 0, skipRemaining = 0, totCost = 0;
    const basePts = [{ eq: alloc, label: "Start" }], simPts = [{ eq: alloc, label: "Start" }];

    const rows = rawList.map((t, i) => {
      const [inTs, outTs, inP, outP, inBs, inSs, outBs, outSs, bars, openFlag, inInds, outInds, inRsi, outRsi, inAdx, outAdx, storedReason] = t;
      const origReason = storedReason || (openFlag ? "M2M" : "SELL");
      const origPnlPct = inP > 0 ? ((outP / inP) - 1) * 100 : 0;
      const origPnl = alloc * (origPnlPct / 100);
      origEq += origPnl;
      basePts.push({ eq: origEq, label: `#${i + 1} ${outTs}` });

      let isSkipped = false, skipWhy = "", effOutP = outP, effReason = origReason;
      if (skipRemaining > 0 && !openFlag) { isSkipped = true; skipWhy = "COOLDOWN"; skipRemaining--; skipped++; }
      else if (minHold > 0 && !openFlag && bars < minHold && origReason === "SELL") { isSkipped = true; skipWhy = "MIN_HOLD"; skipped++; }
      else if (fixedSl > 0 && origPnlPct < -fixedSl) {
        effOutP = inP * (1 - fixedSl / 100);
        effReason = "SL"; stoppedOut++;
        if (cooldown > 0) skipRemaining = cooldown;
      } else if (origReason === "SL" || origReason === "TSL" || origReason === "ATR_SL" || origReason === "ST_SL") {
        stoppedOut++;
        if (cooldown > 0) skipRemaining = cooldown;
      }

      const units = inP > 0 ? alloc / inP : 0;
      const wholeQty = inP > 0 ? Math.floor(alloc / inP) : 0;
      const exitVal = inP > 0 ? alloc * (effOutP / inP) : alloc;
      const grossPnl = isSkipped ? 0 : (exitVal - alloc);
      const tradeCost = (!isSkipped && !openFlag && costPct > 0) ? alloc * (costPct / 100) : 0;
      totCost += tradeCost;
      const pnl = grossPnl - tradeCost;
      const pnlPct = isSkipped ? 0 : (inP > 0 ? ((effOutP / inP) - 1) * 100 - (!openFlag ? costPct : 0) : 0);
      if (!isSkipped) { eq += pnl; if (eq > peak) peak = eq; simPts.push({ eq, label: `#${i + 1} ${outTs}` }); }
      const ddPct = peak > 0 ? Math.min(100, ((peak - eq) / peak) * 100) : 0;
      return {
        idx: i + 1, inTs, outTs, inP, outP: effOutP, origOutP: outP, inBs, inSs, outBs, outSs, bars,
        openFlag: !!openFlag, inInds: inInds || [], outInds: outInds || [], inRsi, outRsi, inAdx, outAdx,
        exitReason: isSkipped ? skipWhy : effReason, isSkipped,
        amtUsed: alloc, units, wholeQty, exitVal, tradeCost, pnl, pnlPct, origPnl, origPnlPct, cumEq: eq, ddPct,
        dur: fmtHoldDuration(inTs, outTs),
      };
    });
    return { rows, simActive, stoppedOut, skipped, totCost, origNet: origEq - alloc, simNet: eq - alloc, basePts, simPts };
  }
  function indSummaryTitle(inds, rsi, adx) {
    if (!inds || !inds.length) return "";
    const parts = IND_NAMES.map((name, i) => `${name}: ${inds[i] != null ? (IND_LABELS[inds[i]] || "NONE") : "NONE"}${i === 7 && adx != null ? ` (${adx})` : ""}`);
    if (rsi != null) parts.push(`RSI val: ${rsi}`);
    return parts.join("\n");
  }
  function exportBtTradesCsv(ticker, tf) {
    const data = getCachedBtTrades(ticker), raw = (data && data[tf]) || [];
    if (!raw.length) { alert("No trades loaded to export."); return; }
    const sim = simulateBtTrades(raw, state.alloc, state.btSl);
    const csvEsc = v => { const s = String(v ?? ""); return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
    const headers = ["Trade#","Status","Exit_Reason","Ticker","Timeframe","Time_In_IST","Time_Out_IST","Entry_BuyScore","Entry_SellScore","Price_In","Exit_BuyScore","Exit_SellScore","Price_Out","Amount_Used_INR","Units_Virtual","Exit_Value_INR","PnL_INR","PnL_Pct","Bars_Held","Duration","Cum_Equity_INR","Drawdown_Pct","Entry_RSI","Exit_RSI","Entry_ADX","Exit_ADX",...IND_NAMES.map(n=>`Entry_${n}`),...IND_NAMES.map(n=>`Exit_${n}`)];
    const lines = [headers.join(",")];
    for (const r of sim.rows) {
      lines.push([r.idx, r.isSkipped ? "SKIPPED" : (r.openFlag ? "OPEN_M2M" : "CLOSED"), r.exitReason, ticker, tf, r.inTs, r.outTs, r.inBs, r.inSs, r.inP.toFixed(2), r.outBs, r.outSs, r.outP.toFixed(2), r.amtUsed.toFixed(2), r.units.toFixed(4), r.exitVal.toFixed(2), r.pnl.toFixed(2), r.pnlPct.toFixed(2), r.bars, r.dur, r.cumEq.toFixed(2), r.ddPct.toFixed(2), r.inRsi ?? "", r.outRsi ?? "", r.inAdx ?? "", r.outAdx ?? "", ...IND_NAMES.map((_, i) => r.inInds[i] != null ? (IND_LABELS[r.inInds[i]] || "") : ""), ...IND_NAMES.map((_, i) => r.outInds[i] != null ? (IND_LABELS[r.outInds[i]] || "") : "")].map(csvEsc).join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `${ticker}_${tf}_backtest_trades.csv`; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 500);
  }
  function renderBtTradesPanel(ticker, tf, inModal) {
    const key = `${ticker}|${tf}`, cached = getCachedBtTrades(ticker);
    if (!cached) {
      ensureBtTradesLoaded(ticker);
      const err = BT_TRADE_ERR.get(ticker);
      return `<div class="bt-trades-box"><div class="muted">${err ? `Could not load bt_trades/${esc(ticker)}.json (${esc(err)}).` : `Loading trades for ${esc(ticker)} (${esc(tf)})…`}</div></div>`;
    }
    const raw = cached[tf] || [];
    if (!raw.length) return `<div class="bt-trades-box"><div class="muted">No backtest trades recorded for <b>${esc(ticker)} (${esc(tf)})</b>.</div></div>`;
    const ui = getBtTradeUi(ticker, tf);
    const sim = simulateBtTrades(raw, state.alloc, state.btSl);
    const activeRows = sim.rows.filter(x => !x.isSkipped);
    const wins = activeRows.filter(x => x.pnl > 0), losses = activeRows.filter(x => x.pnl <= 0), opens = activeRows.filter(x => x.openFlag);
    const bestTr = activeRows.length ? activeRows.reduce((a, b) => b.pnl > a.pnl ? b : a, activeRows[0]) : { pnl: 0, pnlPct: 0 };
    const worstTr = activeRows.length ? activeRows.reduce((a, b) => b.pnl < a.pnl ? b : a, activeRows[0]) : { pnl: 0, pnlPct: 0 };
    const wr = activeRows.length ? (wins.length / activeRows.length) * 100 : 0;
    const tdef = TFS.find(x => x.id === tf) || {};
    const slTag = sim.simActive ? ` · SL Sim: ${state.btSl.fixedSl ? `SL ${state.btSl.fixedSl}% ` : ""}${state.btSl.minHold ? `Hold≥${state.btSl.minHold}b ` : ""}${state.btSl.cooldown ? `CD ${state.btSl.cooldown}b` : ""}` : "";

    let filtered = sim.rows.filter(x => {
      if (ui.filter === "WIN") return !x.isSkipped && x.pnl > 0;
      if (ui.filter === "LOSS") return !x.isSkipped && x.pnl <= 0;
      if (ui.filter === "OPEN") return x.openFlag;
      if (ui.filter === "SL") return x.exitReason === "SL" || x.exitReason === "TSL";
      return true;
    });
    const dir = ui.dir === "d" ? -1 : 1;
    filtered.sort((a, b) => (ui.sort === "inTs" || ui.sort === "outTs") ? String(a[ui.sort]).localeCompare(String(b[ui.sort])) * dir : ((a[ui.sort] ?? 0) - (b[ui.sort] ?? 0)) * dir);
    const size = ui.size || 50, pages = Math.max(1, Math.ceil(filtered.length / size));
    ui.page = Math.min(Math.max(1, ui.page), pages);
    const slice = filtered.slice((ui.page - 1) * size, ui.page * size);
    const arrow = k => ui.sort === k ? (ui.dir === "a" ? " ▲" : " ▼") : "";

    const head = `<thead><tr>
      <th class="sortable" data-bttr-sort="${esc(key)}|idx">#${arrow("idx")}</th><th>Status</th>
      <th class="left sortable" data-bttr-sort="${esc(key)}|inTs">Time In (IST)${arrow("inTs")}</th>
      <th class="left sortable" data-bttr-sort="${esc(key)}|outTs">Time Out (IST)${arrow("outTs")}</th>
      <th>Call / Score</th><th class="right sortable" data-bttr-sort="${esc(key)}|inP">Price In${arrow("inP")}</th>
      <th>Exit / Reason</th><th class="right sortable" data-bttr-sort="${esc(key)}|outP">Price Out${arrow("outP")}</th>
      <th class="right">Amt Used</th><th class="right">Units</th><th class="right">Exit Value</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|pnl">P&amp;L (₹)${arrow("pnl")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|pnlPct">P&amp;L (%)${arrow("pnlPct")}</th>
      <th class="sortable" data-bttr-sort="${esc(key)}|bars">Bars / Hold${arrow("bars")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|cumEq">Cum. Eq (₹)${arrow("cumEq")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|ddPct">DD%${arrow("ddPct")}</th></tr></thead>`;

    const body = slice.map(tr => {
      const isExp = ui.expRows.has(tr.idx);
      const exCls = (tr.exitReason === "SL" || tr.exitReason === "TSL") ? "sig-SL" : (tr.openFlag ? "sig-N" : (tr.isSkipped ? "sig-X" : "sig-S"));
      let h = `<tr class="bt-tr-row ${tr.isSkipped ? "skipped" : ""}" data-bttr-exp="${esc(key)}|${tr.idx}">
        <td class="mono dim">${isExp ? "▾" : "▸"} ${tr.idx}</td>
        <td><span class="status-pill status-${tr.isSkipped ? "CLOSED" : (tr.openFlag ? "OPEN" : ((tr.exitReason === "SL" || tr.exitReason === "TSL") ? "SL" : "CLOSED"))}">${tr.isSkipped ? "SKIP" : (tr.openFlag ? "M2M" : (tr.exitReason === "SL" || tr.exitReason === "TSL" ? tr.exitReason : "CLD"))}</span></td>
        <td class="left mono" style="font-size:11px;">${esc(tr.inTs)}</td>
        <td class="left mono" style="font-size:11px;">${tr.openFlag ? `<span class="warn">${esc(tr.outTs)} (Open)</span>` : esc(tr.outTs)}</td>
        <td title="${esc(indSummaryTitle(tr.inInds, tr.inRsi, tr.inAdx))}"><span class="sig-pill sig-B">BUY</span> <span class="mono muted" style="font-size:10px;">B:${tr.inBs}/S:${tr.inSs}</span></td>
        <td class="right mono">${num(tr.inP)}</td>
        <td title="${esc(indSummaryTitle(tr.outInds, tr.outRsi, tr.outAdx))}"><span class="sig-pill ${exCls}">${esc(tr.exitReason)}</span> <span class="mono muted" style="font-size:10px;">B:${tr.outBs}/S:${tr.outSs}</span></td>
        <td class="right mono">${num(tr.outP)}</td>
        <td class="right mono dim">${inr(tr.amtUsed)}</td>
        <td class="right mono dim">${tr.units >= 1 ? num(tr.units, 2) : tr.units.toFixed(4)}</td>
        <td class="right mono">${inr(tr.exitVal)}</td>
        <td class="right mono ${clsPnL(tr.pnl)}" style="font-weight:700;">${inr(tr.pnl, true)}</td>
        <td class="right mono ${clsPnL(tr.pnlPct)}">${pct(tr.pnlPct)}</td>
        <td class="mono dim">${tr.bars}b${tr.dur ? ` <span style="font-size:10px;">· ${esc(tr.dur)}</span>` : ""}</td>
        <td class="right mono ${clsPnL(tr.cumEq - state.alloc)}">${inr(tr.cumEq)}</td>
        <td class="right mono neg">-${tr.ddPct.toFixed(2)}%</td></tr>`;
      if (isExp) {
        const cmpRows = IND_NAMES.map((name, i) => {
          const iIdx = tr.inInds[i], oIdx = tr.outInds[i];
          const iLbl = (iIdx != null ? (IND_LABELS[iIdx] || "NONE") : "—") + (i === 7 && tr.inAdx != null ? ` (${tr.inAdx})` : "");
          const oLbl = (oIdx != null ? (IND_LABELS[oIdx] || "NONE") : "—") + (i === 7 && tr.outAdx != null ? ` (${tr.outAdx})` : "");
          return `<tr><td class="left"><b>${esc(name)}</b></td><td class="${indStateClass(iLbl)}" style="font-weight:600;">${esc(iLbl)}</td><td class="${indStateClass(oLbl)}" style="font-weight:600;">${esc(oLbl)}</td></tr>`;
        }).join("");
        h += `<tr class="detail-row"><td colspan="16" style="padding:10px 14px;background:#080e1a;"><div style="font-size:11px;color:var(--accent);font-weight:700;margin-bottom:6px;">Trade #${tr.idx} Indicator Audit — Entry (${esc(tr.inTs)} · RSI ${tr.inRsi ?? "—"}) vs Exit (${esc(tr.outTs)} · ${esc(tr.exitReason)} · RSI ${tr.outRsi ?? "—"})</div><div class="table-wrap" style="max-width:680px;"><table class="ind-grid-table"><thead><tr><th class="left">Indicator</th><th>At Entry (B:${tr.inBs}/S:${tr.inSs})</th><th>At Exit (B:${tr.outBs}/S:${tr.outSs})</th></tr></thead><tbody>${cmpRows}</tbody></table></div></td></tr>`;
      }
      return h;
    }).join("");

    return `<div class="bt-trades-box">
      <div class="bt-trades-head">
        <div class="bt-trades-title">${esc(ticker)} · ${esc(tf)} — ${sim.rows.length} Trades <span class="muted" style="font-weight:400;">(${esc(tdef.bt_window || "6mo")}${esc(slTag)})</span></div>
        <div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center;">
          <button class="tile ${ui.filter === "ALL" ? "active" : ""}" data-bttr-filter="${esc(key)}|ALL">All (${sim.rows.length})</button>
          <button class="tile ${ui.filter === "WIN" ? "active t-buy" : ""}" data-bttr-filter="${esc(key)}|WIN">Win (${wins.length})</button>
          <button class="tile ${ui.filter === "LOSS" ? "active t-sell" : ""}" data-bttr-filter="${esc(key)}|LOSS">Loss (${losses.length})</button>
          ${sim.stoppedOut ? `<button class="tile ${ui.filter === "SL" ? "active t-warn" : ""}" data-bttr-filter="${esc(key)}|SL">SL (${sim.stoppedOut})</button>` : ""}
          ${opens.length ? `<button class="tile ${ui.filter === "OPEN" ? "active" : ""}" data-bttr-filter="${esc(key)}|OPEN">Open (${opens.length})</button>` : ""}
          ${[25,50,9999].map(n => `<button class="tile ${ui.size === n ? "active" : ""}" data-bttr-size="${esc(key)}|${n}">${n >= 9999 ? "All" : n}</button>`).join("")}
          ${!inModal ? `<button class="btn btn-sm" data-bttr-modal="${esc(key)}">⛶ Full</button>` : ""}
          <button class="btn btn-sm btn-primary" data-bttr-csv="${esc(key)}">⬇ CSV</button>
        </div>
      </div>
      <div class="bt-mini-kpis">
        <div class="bt-mini-kpi"><div class="l">Active (W/L)</div><div class="v">${activeRows.length} <span class="muted" style="font-size:10.5px;">(${wins.length}/${losses.length})</span></div></div>
        <div class="bt-mini-kpi"><div class="l">Win Rate</div><div class="v ${wr >= 50 ? "pos" : "neg"}">${wr.toFixed(1)}%</div></div>
        <div class="bt-mini-kpi"><div class="l">Stopped / Skipped</div><div class="v warn">${sim.stoppedOut} / ${sim.skipped}</div></div>
        <div class="bt-mini-kpi"><div class="l">Est. Costs (${state.btSl.costPct}%)</div><div class="v neg">-${inr(sim.totCost)}</div></div>
        <div class="bt-mini-kpi"><div class="l">Best / Worst</div><div class="v" style="font-size:11.5px;"><span class="pos">${inr(bestTr.pnl, true)}</span> / <span class="neg">${inr(worstTr.pnl, true)}</span></div></div>
        ${sim.simActive ? `<div class="bt-mini-kpi"><div class="l">Raw Signal P&amp;L</div><div class="v ${clsPnL(sim.origNet)}">${inr(sim.origNet, true)}</div></div>` : ""}
        <div class="bt-mini-kpi"><div class="l">${sim.simActive ? "Net (SL+Cost)" : "Net P&amp;L"}</div><div class="v ${clsPnL(sim.simNet)}">${inr(sim.simNet, true)} <span style="font-size:10px;">(${pct((sim.simNet / state.alloc) * 100, 1)})</span></div></div>
      </div>
      ${buildEquitySvg(sim.simPts, state.alloc, inModal ? 120 : 96, sim.simActive ? sim.basePts : null)}
      <div class="table-wrap" style="max-height:${inModal ? "58vh" : "500px"};overflow:auto;"><table class="ind-grid-table">${head}<tbody>${body || `<tr><td colspan="16" class="muted" style="padding:16px;">No trades match filter.</td></tr>`}</tbody></table></div>
      <div class="pager" style="margin-top:8px;"><span>Showing <b class="mono">${filtered.length ? (ui.page - 1) * size + 1 : 0}–${Math.min(filtered.length, ui.page * size)}</b> of <b class="mono">${filtered.length}</b></span><div class="pager-btns"><button class="btn btn-sm" data-bttr-pg="${esc(key)}|${ui.page - 1}" ${ui.page <= 1 ? "disabled" : ""}>‹ Prev</button><span class="mono" style="padding:0 6px;">${ui.page} / ${pages}</span><button class="btn btn-sm" data-bttr-pg="${esc(key)}|${ui.page + 1}" ${ui.page >= pages ? "disabled" : ""}>Next ›</button></div></div>
    </div>`;
  }

  // ---------------- PAGE 3: UNIVERSE ----------------
  function renderUniverse() {
    renderHealthHeader();
    const all = D.universe || [];
    const cntL = all.filter(u => u.cap === "LARGE").length, cntM = all.filter(u => u.cap === "MID").length, cntS = all.filter(u => u.cap === "SMALL").length;
    const passCnt = all.filter(u => u.g).length, scored = all.filter(u => u.sc != null);
    const avgSc = scored.length ? scored.reduce((a, b) => a + b.sc, 0) / scored.length : 0;
    document.getElementById("uni-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Universe Size</div><div class="kpi-val">${all.length}</div><div class="kpi-sub">from universe.csv</div></div>
      <div class="kpi"><div class="kpi-label">Large Cap</div><div class="kpi-val" style="color:#7dd3fc;">${cntL}</div><div class="kpi-sub">NIFTY 100</div></div>
      <div class="kpi"><div class="kpi-label">Mid Cap</div><div class="kpi-val" style="color:#d8b4fe;">${cntM}</div><div class="kpi-sub">NIFTY Midcap 150</div></div>
      <div class="kpi"><div class="kpi-label">Small Cap</div><div class="kpi-val warn">${cntS}</div><div class="kpi-sub">NIFTY Smallcap 250</div></div>
      <div class="kpi"><div class="kpi-label">Passing Gate</div><div class="kpi-val pos">${passCnt}</div><div class="kpi-sub">ROE&gt;10% &amp; D/E&lt;1.5</div></div>
      <div class="kpi"><div class="kpi-label">Avg Score</div><div class="kpi-val">${avgSc.toFixed(1)}</div><div class="kpi-sub">0–100 within cap</div></div>`;

    renderTileGroup("uni-cap-tiles", "Cap", [
      { v: "", l: "All", c: all.length }, { v: "LARGE", l: "Large", c: cntL }, { v: "MID", l: "Mid", c: cntM }, { v: "SMALL", l: "Small", c: cntS },
    ], state.uni.cap, "data-uni-cap");
    renderTileGroup("uni-gate-tiles", "Gate", [
      { v: "", l: "All" }, { v: "pass", l: "PASS", cls: "t-buy", c: passCnt }, { v: "fail", l: "Below", c: all.length - passCnt },
    ], state.uni.gate, "data-uni-gate");
    renderTileGroup("uni-size-tiles", "Rows", [
      { v: 50, l: "50" }, { v: 100, l: "100" }, { v: 250, l: "250" }, { v: 9999, l: "All" },
    ], state.uni.size, "data-uni-size");
    const uSecMap = new Map();
    for (const u of all) uSecMap.set(u.sec, (uSecMap.get(u.sec) || 0) + 1);
    const uSecItems = [{ v: "", l: "All", c: all.length }, ...[...uSecMap.entries()].sort((a, b) => b[1] - a[1]).map(([s, c]) => ({ v: s, l: s, c }))];
    renderTileGroup("uni-sector-tiles", "", uSecItems, state.uni.sector, "data-uni-sec");

    const q = document.getElementById("uni-search").value.trim().toUpperCase();
    const { sector: sec, cap, gate, size } = state.uni;
    let rows = all.filter(u => {
      if (q && !(u.t.toUpperCase().includes(q) || (u.n || "").toUpperCase().includes(q) || (u.sec || "").toUpperCase().includes(q))) return false;
      if (sec && u.sec !== sec) return false; if (cap && u.cap !== cap) return false;
      if (gate === "pass" && !u.g) return false; if (gate === "fail" && u.g) return false;
      return true;
    });
    const sk = state.uni.sort, dir = state.uni.dir === "d" ? -1 : 1;
    rows.sort((a, b) => {
      let x = a[sk], y = b[sk]; if (sk === "c") { x = liveClose(a.t) ?? a.c; y = liveClose(b.t) ?? b.c; }
      if (x == null && y == null) return 0; if (x == null) return 1; if (y == null) return -1;
      return typeof x === "string" ? x.localeCompare(y) * dir : (x - y) * dir;
    });
    document.getElementById("uni-count").textContent = `${rows.length} stocks`;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    state.uni.page = Math.min(Math.max(1, state.uni.page), pages);
    const slice = rows.slice((state.uni.page - 1) * size, state.uni.page * size);
    const arrow = k => state.uni.sort === k ? (state.uni.dir === "a" ? " ▲" : " ▼") : "";
    const head = `<thead><tr><th class="left sortable" data-uni-sort="t">Ticker${arrow("t")}</th><th class="left sortable" data-uni-sort="n">Company${arrow("n")}</th><th class="right sortable" data-uni-sort="c">Close (₹)${arrow("c")}</th><th class="left sortable" data-uni-sort="sec">Sector${arrow("sec")}</th><th class="sortable" data-uni-sort="cap">Cap${arrow("cap")}</th><th class="right sortable" data-uni-sort="mc">MCap (₹ Cr)${arrow("mc")}</th><th class="sortable" data-uni-sort="sc">Fund. Score${arrow("sc")}</th><th class="left">Selection Basis</th><th>Gate</th></tr></thead>`;
    const body = slice.map(u => {
      const scPct = u.sc != null ? Math.min(100, Math.max(0, u.sc)) : 0;
      const scColor = scPct >= 65 ? "var(--buy)" : scPct >= 40 ? "var(--warn)" : "var(--sell)";
      const basis = [`ROE ${u.roe != null ? pctRaw(u.roe, 1) : "N/A"}`, `OPM ${u.opm != null ? pctRaw(u.opm, 1) : "N/A"}`, `Rev ${u.rg != null ? pctRaw(u.rg, 1) : "N/A"}`, `Earn ${u.eg != null ? pctRaw(u.eg, 1) : "N/A"}`, `D/E ${u.de != null ? u.de.toFixed(2) : "N/A"}`, `P/E ${u.pe != null ? u.pe.toFixed(1) : "N/A"}`, `(${u.mu ?? 0}/6)`].join(" · ");
      return `<tr class="data-row"><td class="left"><b>${esc(u.t)}</b><button type="button" class="jump-link" data-jump-sc="${esc(u.t)}">Live</button><button type="button" class="jump-link" data-jump-bt="${esc(u.t)}|BEST">BT</button></td><td class="left dim" style="max-width:210px;overflow:hidden;text-overflow:ellipsis;" title="${esc(u.n)}">${esc(u.n)}</td><td class="right mono">${num(liveClose(u.t) ?? u.c)}</td><td class="left dim">${esc(u.sec)}</td><td><span class="cap-pill cap-${esc(u.cap)}">${esc(u.cap)}</span></td><td class="right mono dim">${u.mc != null ? Math.round(u.mc).toLocaleString("en-IN") : "—"}</td><td class="mono"><b>${u.sc != null ? u.sc.toFixed(1) : "—"}</b><span class="bar-bg"><span class="bar-fill" style="width:${scPct}%;background:${scColor};"></span></span></td><td class="left muted" style="font-size:11px;">${esc(basis)}</td><td>${u.g ? `<span class="sig-pill sig-B">PASS</span>` : `<span class="sig-pill sig-N">NO</span>`}</td></tr>`;
    }).join("");
    document.getElementById("uni-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="9" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    document.getElementById("uni-pager").innerHTML = pagerHtml(rows.length, state.uni.page, size, "uni");
  }

  // ---------------- PAGE 4: TRADE JOURNAL ----------------
  function groupAnalytics(list, keyFn) {
    const map = new Map();
    for (const tr of list) {
      const k = keyFn(tr); if (!map.has(k)) map.set(k, { key: k, total: 0, closed: 0, wins: 0, gross: 0, charges: 0, net: 0 });
      const g = map.get(k), c = calcTrade(tr);
      g.total++; g.gross += c.gross; g.charges += c.charges; g.net += c.net;
      if (c.isClosed) { g.closed++; if (c.net > 0) g.wins++; }
    }
    return [...map.values()].map(g => ({ ...g, wr: g.closed > 0 ? (g.wins / g.closed) * 100 : null }));
  }
  function renderBestWorstList(items) {
    if (!items.length) return `<div class="muted" style="font-size:12px;">Log trades on Page 1 or click "+ Log Manual Trade".</div>`;
    const sorted = [...items].sort((a, b) => b.net - a.net);
    const best = sorted.slice(0, 5), worst = sorted.filter(x => x.net < 0).slice(-5).reverse();
    const rowHtml = g => `<div style="display:flex;justify-content:space-between;align-items:center;padding:5px 0;border-bottom:1px solid rgba(34,48,75,.5);font-size:12px;"><span><b>${esc(g.key)}</b> <span class="muted">(${g.total} tr${g.wr != null ? " · WR " + g.wr.toFixed(0) + "%" : ""})</span></span><span class="mono ${clsPnL(g.net)}" style="font-weight:700;">${inr(g.net, true)}</span></div>`;
    return `<div style="font-size:11px;color:var(--buy);font-weight:700;margin-bottom:3px;text-transform:uppercase;">Top Performers</div>${best.map(rowHtml).join("")}<div style="font-size:11px;color:var(--sell);font-weight:700;margin:10px 0 3px;text-transform:uppercase;">Worst Performers</div>${worst.length ? worst.map(rowHtml).join("") : `<div class="muted" style="font-size:11.5px;">No losing entries yet.</div>`}`;
  }
  function renderTrades() {
    renderHealthHeader();
    renderTileGroup("tr-status-tiles", "Status", [
      { v: "", l: "All", c: state.trades.length },
      { v: "OPEN", l: "Open", c: state.trades.filter(t => !t.isExited).length },
      { v: "CLOSED", l: "Closed", c: state.trades.filter(t => t.isExited).length },
    ], state.tr.status, "data-tr-status");
    renderTileGroup("tr-tf-tiles", "Timeframe", [
      { v: "", l: "All" }, ...TFS.map(t => ({ v: t.id, l: t.label })),
    ], state.tr.tf, "data-tr-tf");

    const ps = portfolioStats(state.trades);
    const closedChrono = state.trades.filter(t => t.isExited).sort((a, b) => String(a.exitDate || a.updatedAt).localeCompare(String(b.exitDate || b.updatedAt)));
    let runEq = 0;
    const eqPts = closedChrono.length ? [{ eq: 0, label: "Start" }, ...closedChrono.map(t => { runEq += calcTrade(t).net; return { eq: runEq, label: `${t.ticker} (${t.exitDate || ""})` }; })] : [];
    document.getElementById("tr-equity-chart").innerHTML = eqPts.length >= 2 ? buildEquitySvg(eqPts, 0, 100) : "";

    document.getElementById("tr-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Total Trades</div><div class="kpi-val">${ps.total}</div><div class="kpi-sub">${ps.closedCount} closed · ${ps.openCount} open</div></div>
      <div class="kpi"><div class="kpi-label">Overall Net P&amp;L</div><div class="kpi-val ${clsPnL(ps.overall)}">${inr(ps.overall, true)}</div><div class="kpi-sub">After ${inr(ps.totalCharges)} charges</div></div>
      <div class="kpi"><div class="kpi-label">Realized P&amp;L</div><div class="kpi-val ${clsPnL(ps.realized)}">${inr(ps.realized, true)}</div><div class="kpi-sub">Closed trades only</div></div>
      <div class="kpi"><div class="kpi-label">Unrealized P&amp;L</div><div class="kpi-val ${clsPnL(ps.unrealized)}">${inr(ps.unrealized, true)}</div><div class="kpi-sub">Open vs latest Close</div></div>
      <div class="kpi"><div class="kpi-label">Win Rate</div><div class="kpi-val">${ps.wr != null ? ps.wr.toFixed(1) + "%" : "—"}</div><div class="kpi-sub">${ps.wins} winners / ${ps.closedCount} closed</div></div>
      <div class="kpi"><div class="kpi-label">Profit Factor</div><div class="kpi-val ${ps.pf != null && ps.pf >= 1 ? "pos" : "neg"}">${ps.pf === Infinity ? "∞" : (ps.pf != null ? ps.pf.toFixed(2) : "—")}</div><div class="kpi-sub">Closed trades</div></div>`;

    const byTf = groupAnalytics(state.trades, t => t.tf || "1D").sort((a, b) => b.net - a.net);
    const maxAbs = Math.max(1, ...byTf.map(g => Math.abs(g.net)));
    document.getElementById("tr-by-tf").innerHTML = `<thead><tr><th class="left">TF</th><th>Tr</th><th>WR%</th><th class="right">Charges</th><th class="right">Net P&amp;L</th><th>Visual</th></tr></thead><tbody>` +
      (byTf.length ? byTf.map(g => `<tr><td class="left"><b>${esc(g.key)}</b></td><td class="mono">${g.total}</td><td class="mono">${g.wr != null ? g.wr.toFixed(0) + "%" : "—"}</td><td class="right mono dim">${inr(g.charges)}</td><td class="right mono ${clsPnL(g.net)}" style="font-weight:700;">${inr(g.net, true)}</td><td><span class="bar-bg" style="width:60px;margin:0;"><span class="bar-fill" style="width:${Math.round(Math.abs(g.net)/maxAbs*100)}%;background:${g.net >= 0 ? "var(--buy)" : "var(--sell)"};"></span></span></td></tr>`).join("") : `<tr><td colspan="6" class="muted" style="padding:14px;">No trades logged yet.</td></tr>`) + `</tbody>`;
    document.getElementById("tr-best-worst-stock").innerHTML = renderBestWorstList(groupAnalytics(state.trades, t => t.ticker));
    document.getElementById("tr-best-worst-combo").innerHTML = renderBestWorstList(groupAnalytics(state.trades, t => `${t.ticker} · ${t.tf || "1D"}`));

    const q = document.getElementById("tr-search").value.trim().toUpperCase();
    const filtered = state.trades.filter(t => {
      if (q && !t.ticker.toUpperCase().includes(q)) return false;
      if (state.tr.status === "OPEN" && t.isExited) return false;
      if (state.tr.status === "CLOSED" && !t.isExited) return false;
      if (state.tr.tf && t.tf !== state.tr.tf) return false;
      return true;
    }).sort((a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || ""));
    document.getElementById("tr-log-count").textContent = `${filtered.length} trade${filtered.length === 1 ? "" : "s"}`;
    const head = `<thead><tr><th class="left">Ticker</th><th>TF</th><th>Entry</th><th class="right">Entry Price</th><th class="right">Qty</th><th class="right">SL / Tgt</th><th>Exit</th><th class="right">Exit / Live</th><th class="right">Charges</th><th class="right">Gross</th><th class="right">Net P&amp;L</th><th>Status</th><th>Actions</th></tr></thead>`;
    const body = filtered.map(tr => {
      const c = calcTrade(tr);
      const slTxt = c.sl != null || c.tgt != null ? `${c.sl != null ? num(c.sl) : "—"} / ${c.tgt != null ? num(c.tgt) : "—"}` : "—";
      return `<tr class="data-row"><td class="left"><b>${esc(tr.ticker)}</b>${c.slHit ? ` <span class="sig-pill sig-SL" style="font-size:9px;padding:0 4px;">SL HIT</span>` : ""}${tr.notes ? `<div class="tk-sub">${esc(tr.notes)}</div>` : ""}</td><td><b>${esc(tr.tf || "1D")}</b></td><td><span class="sig-pill ${tr.side === "SELL" ? "sig-S" : "sig-B"}">${esc(tr.entrySignal || tr.side)}</span><div class="muted" style="font-size:10px;">${esc(tr.entryDate || "")}</div></td><td class="right mono">${num(c.entry)}</td><td class="right mono">${c.qty}</td><td class="right mono dim">${slTxt}</td><td>${c.isClosed ? `<span class="sig-pill sig-N">${esc(tr.exitSignal || "EXIT")}</span><div class="muted" style="font-size:10px;">${esc(tr.exitDate || "")}</div>` : `<span class="muted">Mark</span>`}</td><td class="right mono">${num(c.refPrice)}</td><td class="right mono dim">${inr(c.charges)}</td><td class="right mono ${clsPnL(c.gross)}">${inr(c.gross, true)}</td><td class="right mono ${clsPnL(c.net)}" style="font-weight:700;">${inr(c.net, true)}<div style="font-size:10px;font-weight:400;">${pct(c.netPct)}</div></td><td><span class="status-pill status-${c.isClosed ? "CLOSED" : "OPEN"}">${c.isClosed ? "CLOSED" : "OPEN"}</span></td><td><button class="btn btn-sm" data-edit-trade="${esc(tr.id)}">Edit</button> <button class="btn btn-sm btn-sell" data-del-trade="${esc(tr.id)}">Del</button></td></tr>`;
    }).join("");
    document.getElementById("tr-log-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="13" class="muted" style="padding:24px;">No trades logged yet.</td></tr>`}</tbody>`;
  }

  // ---------------- PAGES 6 & 7: GOLD & SILVER ACCUMULATION TERMINAL ----------------
  const TROY_OZ_G = 31.1034768;
  const DEFAULT_METALS = {
    updated_ist: "2026-12-27 23:30",
    source: "snapshot",
    troy_oz_g: TROY_OZ_G,
    india_duty_pct: 15,
    india_gst_pct: 3,
    usd_inr: { price: 92.88, chg_1d: 0.12, chg_1m: 0.85, chg_3m: 1.65, unit: "₹" },
    gsr: {
      current: 85.8, chg_1d: 0.42, avg_1y: 71.4, min_1y: 43.2, max_1y: 89.6,
      history: [
        ["2026-01-15", 48.5], ["2026-01-29", 43.2], ["2026-02-20", 52.8], ["2026-03-18", 59.4],
        ["2026-04-15", 64.1], ["2026-05-15", 68.7], ["2026-06-15", 72.3], ["2026-07-15", 75.8],
        ["2026-08-18", 78.9], ["2026-09-15", 81.2], ["2026-10-15", 84.5], ["2026-11-15", 87.1],
        ["2026-12-05", 85.1], ["2026-12-27", 85.8],
      ],
    },
    gold: {
      ticker: "GC=F", price_usd: 3638.0, prev_usd: 3655.0, chg_1d: -0.47, chg_1w: -1.15, chg_1m: -4.2,
      chg_3m: -8.6, chg_6m: -14.8, chg_1y: -6.4, high_52w: 5255.0, low_52w: 3510.0, dd_52w: -30.8,
      sma50: 3860.0, sma200: 4180.0, ema50: 3840.0, ema200: 4140.0, rsi14: 37.8, adx14: 26.4,
      atr_pct: 1.55, volatility_30d: 17.6,
      signal: { s: "S", bs: 2, ss: 3, ns: "", ts: "2026-12-26" },
      etf: { ticker: "GOLDBEES.NS", price: 103.5, chg_1d: -0.35, s: "N", bs: 2, ss: 2, rsi14: 40.2 },
      history: [
        ["2026-01-15", 4680], ["2026-01-29", 5255], ["2026-02-20", 4940], ["2026-03-18", 4720],
        ["2026-04-15", 4580], ["2026-05-15", 4420], ["2026-06-15", 4270], ["2026-07-15", 4180],
        ["2026-08-18", 4040], ["2026-09-15", 3960], ["2026-10-15", 3840], ["2026-11-15", 3745],
        ["2026-12-05", 3690], ["2026-12-27", 3638],
      ],
    },
    silver: {
      ticker: "SI=F", price_usd: 42.4, prev_usd: 42.78, chg_1d: -0.89, chg_1w: -2.1, chg_1m: -6.8,
      chg_3m: -13.9, chg_6m: -28.4, chg_1y: -21.5, high_52w: 121.65, low_52w: 39.8, dd_52w: -65.1,
      sma50: 47.2, sma200: 59.5, ema50: 46.8, ema200: 58.1, rsi14: 33.4, adx14: 31.2,
      atr_pct: 3.15, volatility_30d: 36.8,
      signal: { s: "S", bs: 1, ss: 4, ns: "", ts: "2026-12-26" },
      etf: { ticker: "SILVERBEES.NS", price: 132.4, chg_1d: -0.75, s: "S", bs: 1, ss: 3, rsi14: 35.6 },
      history: [
        ["2026-01-15", 96.5], ["2026-01-29", 121.65], ["2026-02-20", 93.6], ["2026-03-18", 79.4],
        ["2026-04-15", 71.5], ["2026-05-15", 64.3], ["2026-06-15", 59.1], ["2026-07-15", 55.1],
        ["2026-08-18", 51.2], ["2026-09-15", 48.8], ["2026-10-15", 45.4], ["2026-11-15", 43.0],
        ["2026-12-05", 43.4], ["2026-12-27", 42.4],
      ],
    },
    macro: {
      dxy: { label: "US Dollar Index (DXY)", ticker: "DX-Y.NYB", price: 106.09, chg_1d: 0.14, chg_1m: 1.85, chg_3m: 3.4, unit: "" },
      us10y: { label: "US 10Y Treasury Yield", ticker: "^TNX", price: 5.02, chg_1d: 0.03, chg_1m: 0.28, chg_3m: 0.54, unit: "%" },
      inr: { label: "USD / INR", ticker: "INR=X", price: 92.88, chg_1d: 0.12, chg_1m: 0.85, chg_3m: 1.65, unit: "₹" },
      crude: { label: "WTI Crude Oil", ticker: "CL=F", price: 74.2, chg_1d: 0.45, chg_1m: 2.1, chg_3m: 4.0, unit: "$" },
      spx: { label: "S&P 500", ticker: "^GSPC", price: 7430.93, chg_1d: 0.28, chg_1m: 2.3, chg_3m: 5.8, unit: "" },
      vix: { label: "CBOE VIX (Fear)", ticker: "^VIX", price: 14.82, chg_1d: -1.4, chg_1m: -6.5, chg_3m: -11.2, unit: "" },
      nifty: { label: "NIFTY 50", ticker: "^NSEI", price: 24180.0, chg_1d: 0.22, chg_1m: -1.1, chg_3m: 1.4, unit: "" },
      copper: { label: "COMEX Copper", ticker: "HG=F", price: 4.42, chg_1d: -0.35, chg_1m: -2.4, chg_3m: -4.2, unit: "$/lb" },
    },
    news: {
      gold: [
        { title: "Higher-for-Longer Fed Policy Pressures Non-Yielding Bullion", source: "Macro Briefing", date: "2026-12-27", cat: "Fed & Rates", sentiment: "bearish", summary: "Sticky inflation prints have kept hawkish Fed rate expectations elevated, driving US Treasury yields near 5% and raising the opportunity cost of holding gold.", url: "" },
        { title: "US Dollar Index Near Multi-Month Highs (~106) Weighs on Spot Gold", source: "Macro Briefing", date: "2026-12-26", cat: "USD & Yields", sentiment: "bearish", summary: "A strong dollar caps USD-denominated gold rallies, though concurrent INR depreciation cushions domestic Indian rupee prices.", url: "" },
        { title: "Emerging-Market Central Banks Continue Sovereign Gold Accumulation", source: "World Gold Council", date: "2026-12-22", cat: "Central Banks", sentiment: "bullish", summary: "Persistent official-sector buying to diversify reserves provides a durable long-term floor beneath gold even during western tightening cycles.", url: "" },
        { title: "India Customs Duty at 15% + 3% GST Supports Domestic Landed Premium", source: "India Policy", date: "2026-12-20", cat: "India / Policy", sentiment: "mixed", summary: "Effective import duty (10% BCD + 5% AIDC) plus 3% GST sets Indian 24K rates ~18.45% above raw USD→INR parity. Watch upcoming Union Budget announcements closely.", url: "" },
        { title: "Global Central Banks Synchronize Tighter Liquidity Cycles", source: "Markets Desk", date: "2026-12-19", cat: "Fed & Rates", sentiment: "bearish", summary: "Sticky energy-driven inflation has kept the Fed, ECB, BoE, and BoJ cautious about cutting early; analysts expect clearer easing tailwinds later in 2027.", url: "" },
        { title: "Subdued VIX (~14.8) Keeps Safe-Haven Premium Muted", source: "Volatility Desk", date: "2026-12-18", cat: "Geopolitics", sentiment: "neutral", summary: "Low equity volatility signals market complacency, often creating calm consolidation windows for patient, staggered accumulation.", url: "" },
      ],
      silver: [
        { title: "Global Silver on Track for Sixth Consecutive Annual Supply Deficit", source: "Silver Institute", date: "2026-12-26", cat: "Industrial / Solar", sentiment: "bullish", summary: "Total demand continues to outpace flat mine production by ~35–46 Moz in 2026. Most silver is a byproduct of copper/lead/zinc mining, limiting quick supply response.", url: "" },
        { title: "Silver Trades ~65% Below January 2026 All-Time High ($121.65/oz)", source: "Metals Desk", date: "2026-12-27", cat: "USD & Yields", sentiment: "mixed", summary: "After an explosive early-year squeeze, restrictive macro policy triggered a deep correction — improving risk-reward for staggered long-term accumulators.", url: "" },
        { title: "Gold-to-Silver Ratio Rebounds to ~85.8× (vs ~43× Jan 2026 Low)", source: "Ratio Strategy", date: "2026-12-24", cat: "USD & Yields", sentiment: "bullish", summary: "GSR above 80 historically signals silver is deeply discounted relative to gold, rewarding value-focused investors willing to handle 2–3× higher volatility.", url: "" },
        { title: "Solar PV Thrifting Cools Peak Silver Loading per Panel", source: "Industrial Metals", date: "2026-12-23", cat: "Industrial / Solar", sentiment: "bearish", summary: "Early-2026 price spikes accelerated silver substitution and thrifting in photovoltaic cells, tempering near-term solar demand growth while non-PV electronics remain firm.", url: "" },
        { title: "Hawkish Fed & 5% US 10Y Yields Weigh on Speculative Flows", source: "Macro Briefing", date: "2026-12-25", cat: "Fed & Rates", sentiment: "bearish", summary: "Silver absorbs dual pressure: high real yields hurt its monetary appeal while global tightening raises cyclical worries over industrial metal demand.", url: "" },
        { title: "India Silver Import Duty (15%) & 3% GST Elevate Retail Per-Kg Pricing", source: "India Policy", date: "2026-12-20", cat: "India / Policy", sentiment: "mixed", summary: "Domestic Indian buyers face ~18.45% duty+GST markup over raw parity plus physical storage bulk — making SILVERBEES.NS ETF efficient for large core positions.", url: "" },
      ],
    },
  };

  function getMetalsData() {
    const live = D.metals;
    if (live && live.gold && live.silver) return live;
    return DEFAULT_METALS;
  }

  function metalInrPerGram(priceUsd, inrRate, dutyPct, gstPct, mode, customRate) {
    const raw = (priceUsd > 0 && inrRate > 0) ? (priceUsd / TROY_OZ_G) * inrRate : 0;
    const landed = raw * (1 + (Number(dutyPct) || 0) / 100) * (1 + (Number(gstPct) || 0) / 100);
    if (mode === "spot") return { eff: raw, raw, landed };
    if (mode === "custom" && Number(customRate) > 0) return { eff: Number(customRate), raw, landed };
    return { eff: landed, raw, landed };
  }

  function computeAccumulationScore(metal, m, gsr, macro) {
    const factors = [];
    // 1. Drawdown vs 52W High (mean-reversion / value)
    const dd = m.dd_52w ?? 0;
    const ddScore = dd <= -35 ? 92 : dd <= -20 ? 80 : dd <= -10 ? 66 : dd <= -4 ? 50 : 28;
    factors.push({ name: "52W Drawdown (Value)", reading: `${dd.toFixed(1)}% vs High`, score: ddScore, weight: 0.22, note: dd <= -15 ? "Deep discount from peak" : (dd <= -5 ? "Healthy pullback zone" : "Near highs — avoid chasing") });

    // 2. RSI(14) Mean Reversion
    const rsi = m.rsi14 ?? 50;
    const rsiScore = rsi <= 30 ? 95 : rsi <= 40 ? 80 : rsi <= 50 ? 62 : rsi <= 65 ? 45 : 22;
    factors.push({ name: "RSI (14) Momentum", reading: `${rsi.toFixed(1)}`, score: rsiScore, weight: 0.16, note: rsi <= 35 ? "Oversold accumulation zone" : (rsi >= 65 ? "Overbought — wait for dip" : "Neutral momentum") });

    // 3. Trend vs SMA200 (risk control: don't blindly catch falling knife, reward support reclaim)
    const sma200 = m.sma200, sma50 = m.sma50, px = m.price_usd || 0;
    let trScore = 50, trRead = "N/A", trNote = "Waiting for moving averages";
    if (sma200 && sma50) {
      const dist200 = ((px / sma200) - 1) * 100;
      if (px >= sma50 && sma50 >= sma200) { trScore = 68; trRead = `Above 50 & 200 SMA`; trNote = "Confirmed uptrend"; }
      else if (px < sma200 && dist200 < -15) { trScore = 58; trRead = `${dist200.toFixed(1)}% vs 200 SMA`; trNote = "Stretched below 200 SMA — stagger buys"; }
      else if (px < sma200) { trScore = 44; trRead = `${dist200.toFixed(1)}% vs 200 SMA`; trNote = "Corrective trend — SIP preferred"; }
      else { trScore = 60; trRead = `Above 200 SMA`; trNote = "Constructive medium trend"; }
    }
    factors.push({ name: "Trend (50 / 200 SMA)", reading: trRead, score: trScore, weight: 0.14, note: trNote });

    // 4. Gold-to-Silver Ratio (relative value)
    const g = gsr.current ?? 70;
    let gsrScore = 55, gsrNote = "Balanced ratio (60–80)";
    if (metal === "silver") {
      gsrScore = g >= 85 ? 92 : g >= 78 ? 78 : g >= 65 ? 58 : g >= 55 ? 40 : 25;
      gsrNote = g >= 80 ? "Silver historically cheap vs Gold" : (g <= 55 ? "Silver expensive vs Gold" : "Fair relative value");
    } else {
      gsrScore = g <= 55 ? 88 : g <= 65 ? 72 : g <= 80 ? 54 : 38;
      gsrNote = g <= 60 ? "Gold cheap relative to Silver" : (g >= 80 ? "Silver cheaper relative to Gold" : "Fair relative value");
    }
    factors.push({ name: "Gold : Silver Ratio", reading: `${g.toFixed(1)}×`, score: gsrScore, weight: 0.18, note: gsrNote });

    // 5. US Dollar Index (DXY) — inverse
    const dxy = (macro.dxy && macro.dxy.price) || 100;
    const dxyChg = (macro.dxy && macro.dxy.chg_1m) ?? 0;
    const dxyScore = (dxy >= 106 ? 30 : dxy >= 102 ? 46 : dxy <= 98 ? 78 : 62) + (dxyChg < -1 ? 10 : dxyChg > 1.5 ? -8 : 0);
    factors.push({ name: "USD Index (DXY)", reading: `${dxy.toFixed(2)} (${pct(dxyChg, 1)} 1M)`, score: Math.max(10, Math.min(95, dxyScore)), weight: 0.10, note: dxy >= 104 ? "Strong USD = short-term headwind" : "Softer USD = tailwind" });

    // 6. US 10Y Yield (opportunity cost) — inverse
    const y10 = (macro.us10y && macro.us10y.price) || 4.0;
    const y10Chg = (macro.us10y && macro.us10y.chg_1m) ?? 0;
    const yScore = (y10 >= 4.8 ? 28 : y10 >= 4.2 ? 46 : y10 <= 3.5 ? 80 : 62) + (y10Chg < -0.2 ? 12 : y10Chg > 0.2 ? -8 : 0);
    factors.push({ name: "US 10Y Yield", reading: `${y10.toFixed(2)}% (${y10Chg >= 0 ? "+" : ""}${y10Chg.toFixed(2)} 1M)`, score: Math.max(10, Math.min(95, yScore)), weight: 0.10, note: y10 >= 4.5 ? "High yields raise holding cost" : "Moderate/falling yields support bullion" });

    // 7. VIX / Industrial Proxy
    if (metal === "silver") {
      const cu = macro.copper || {};
      const cuChg = cu.chg_1m ?? 0;
      const cuScore = cuChg >= 4 ? 78 : cuChg >= 0 ? 60 : cuChg >= -4 ? 46 : 32;
      factors.push({ name: "Copper (Ind. Demand)", reading: `${cu.price != null ? "$" + cu.price.toFixed(2) : "—"} (${pct(cuChg, 1)} 1M)`, score: cuScore, weight: 0.10, note: cuChg >= 0 ? "Industrial demand supportive" : "Industrial slowdown drag" });
    } else {
      const vix = (macro.vix && macro.vix.price) || 16;
      const vScore = vix >= 25 ? 82 : vix >= 18 ? 64 : 46;
      factors.push({ name: "VIX Safe-Haven", reading: `${vix.toFixed(2)}`, score: vScore, weight: 0.10, note: vix >= 22 ? "Elevated fear supports Gold" : "Calm risk-on mood (good for SIP)" });
    }

    const total = Math.round(factors.reduce((a, f) => a + f.score * f.weight, 0));
    let verdict, cls, tranchePct, summary;
    if (total >= 72) {
      verdict = "STRONG ACCUMULATE"; cls = "strong-buy"; tranchePct = 25;
      summary = `Favorable value + sentiment setup (${total}/100). Consider deploying a larger tranche (~25% of remaining budget or 2× normal SIP) while keeping dry powder for lower levels.`;
    } else if (total >= 58) {
      verdict = "ACCUMULATE (STAGGERED)"; cls = "buy"; tranchePct = 15;
      summary = `Constructive accumulation zone (${total}/100). Good time to add ~15% of your target or run a stepped SIP; macro headwinds (USD/yields) argue against going all-in at once.`;
    } else if (total >= 45) {
      verdict = "NEUTRAL · SIP ONLY"; cls = "neutral"; tranchePct = 8;
      summary = `Mixed macro & technical signals (${total}/100). Stick to disciplined regular SIP (~8% tranche) rather than aggressive lump-sum buying.`;
    } else {
      verdict = "WAIT / PATIENCE"; cls = "wait"; tranchePct = 4;
      summary = `Unfavorable risk-reward right now (${total}/100). Keep purchases minimal and wait for either RSI < 40, a pullback toward support, or easing DXY/yield pressure.`;
    }
    return { total, verdict, cls, tranchePct, summary, factors };
  }

  function buildMetalPriceSvg(hist, sma50, sma200, colorHex, label) {
    if (!hist || hist.length < 2) return `<div class="muted" style="padding:18px;text-align:center;">Insufficient history</div>`;
    const w = 640, h = 165, padL = 48, padR = 12, padT = 12, padB = 22;
    const vals = hist.map(p => p[1]);
    const refs = [sma50, sma200].filter(v => v != null && !isNaN(v));
    let minV = Math.min(...vals, ...refs) * 0.985;
    let maxV = Math.max(...vals, ...refs) * 1.015;
    if (maxV <= minV) { maxV += 1; minV -= 1; }
    const x = i => padL + (i / Math.max(1, hist.length - 1)) * (w - padL - padR);
    const y = v => padT + (1 - (v - minV) / (maxV - minV)) * (h - padT - padB);
    const linePts = hist.map((p, i) => `${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
    const areaPts = `${x(0).toFixed(1)},${(h - padB).toFixed(1)} ${linePts} ${x(hist.length - 1).toFixed(1)},${(h - padB).toFixed(1)}`;
    const yTicks = [0, 0.5, 1].map(t => {
      const v = minV + t * (maxV - minV), yy = y(v).toFixed(1);
      return `<line x1="${padL}" y1="${yy}" x2="${w - padR}" y2="${yy}" stroke="rgba(148,163,184,.12)"/><text x="${padL - 5}" y="${Number(yy) + 3}" fill="#64748b" font-size="9.5" text-anchor="end" font-family="ui-monospace,monospace">${v >= 100 ? Math.round(v) : v.toFixed(1)}</text>`;
    }).join("");
    const refLine = (v, col, lbl) => (v != null && v >= minV && v <= maxV)
      ? `<line x1="${padL}" y1="${y(v).toFixed(1)}" x2="${w - padR}" y2="${y(v).toFixed(1)}" stroke="${col}" stroke-width="1.2" stroke-dasharray="5 4"/><text x="${w - padR - 2}" y="${(y(v) - 3).toFixed(1)}" fill="${col}" font-size="9" text-anchor="end">${lbl}</text>`
      : "";
    const last = hist[hist.length - 1];
    return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="xMidYMid meet">
      ${yTicks}
      ${refLine(sma200, "#a855f7", "SMA200: " + (sma200 >= 100 ? Math.round(sma200) : sma200?.toFixed(2)))}
      ${refLine(sma50, "#38bdf8", "SMA50: " + (sma50 >= 100 ? Math.round(sma50) : sma50?.toFixed(2)))}
      <polygon points="${areaPts}" fill="${colorHex}22"/>
      <polyline points="${linePts}" fill="none" stroke="${colorHex}" stroke-width="2.2"/>
      <circle cx="${x(hist.length - 1).toFixed(1)}" cy="${y(last[1]).toFixed(1)}" r="3.5" fill="${colorHex}" stroke="#fff" stroke-width="1.2"/>
      <text x="${padL}" y="${h - 6}" fill="#64748b" font-size="9">${esc(hist[0][0])}</text>
      <text x="${w / 2}" y="${h - 6}" fill="#64748b" font-size="9" text-anchor="middle">${esc(label)}</text>
      <text x="${w - padR}" y="${h - 6}" fill="#64748b" font-size="9" text-anchor="end">${esc(last[0])}</text>
    </svg>`;
  }

  function buildGsrSvg(gsr) {
    const hist = (gsr && gsr.history) || [];
    if (hist.length < 2) return `<div class="muted" style="padding:18px;text-align:center;">Insufficient GSR history</div>`;
    const w = 640, h = 165, padL = 40, padR = 12, padT = 12, padB = 22;
    const vals = hist.map(p => p[1]);
    let minV = Math.min(...vals, 52) - 2, maxV = Math.max(...vals, 85) + 2;
    const x = i => padL + (i / Math.max(1, hist.length - 1)) * (w - padL - padR);
    const y = v => padT + (1 - (v - minV) / (maxV - minV)) * (h - padT - padB);
    const linePts = hist.map((p, i) => `${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
    const zoneTop = Math.max(padT, y(80)), zoneBot = Math.min(h - padB, y(60));
    const last = hist[hist.length - 1];
    return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="xMidYMid meet">
      <rect x="${padL}" y="${padT}" width="${w - padL - padR}" height="${Math.max(0, zoneTop - padT).toFixed(1)}" fill="rgba(16,185,129,0.08)"/>
      <rect x="${padL}" y="${zoneBot.toFixed(1)}" width="${w - padL - padR}" height="${Math.max(0, h - padB - zoneBot).toFixed(1)}" fill="rgba(245,158,11,0.08)"/>
      <line x1="${padL}" y1="${y(80).toFixed(1)}" x2="${w - padR}" y2="${y(80).toFixed(1)}" stroke="#10b981" stroke-dasharray="4 4" stroke-width="1"/>
      <text x="${w - padR - 3}" y="${(y(80) - 3).toFixed(1)}" fill="#10b981" font-size="9" text-anchor="end">80× Silver Cheap</text>
      <line x1="${padL}" y1="${y(60).toFixed(1)}" x2="${w - padR}" y2="${y(60).toFixed(1)}" stroke="#f59e0b" stroke-dasharray="4 4" stroke-width="1"/>
      <text x="${w - padR - 3}" y="${(y(60) + 10).toFixed(1)}" fill="#fbbf24" font-size="9" text-anchor="end">60× Gold Cheap</text>
      <text x="${padL - 5}" y="${y(maxV - 2).toFixed(1)}" fill="#64748b" font-size="9.5" text-anchor="end" font-family="ui-monospace,monospace">${Math.round(maxV)}</text>
      <text x="${padL - 5}" y="${y(70).toFixed(1)}" fill="#64748b" font-size="9.5" text-anchor="end" font-family="ui-monospace,monospace">70</text>
      <text x="${padL - 5}" y="${y(minV + 2).toFixed(1)}" fill="#64748b" font-size="9.5" text-anchor="end" font-family="ui-monospace,monospace">${Math.round(minV)}</text>
      <polyline points="${linePts}" fill="none" stroke="#38bdf8" stroke-width="2.2"/>
      <circle cx="${x(hist.length - 1).toFixed(1)}" cy="${y(last[1]).toFixed(1)}" r="3.5" fill="#38bdf8" stroke="#fff" stroke-width="1.2"/>
      <text x="${padL}" y="${h - 6}" fill="#64748b" font-size="9">${esc(hist[0][0])}</text>
      <text x="${w / 2}" y="${h - 6}" fill="#64748b" font-size="9" text-anchor="middle">Gold / Silver Ratio (1Y)</text>
      <text x="${w - padR}" y="${h - 6}" fill="#64748b" font-size="9" text-anchor="end">${esc(last[0])}</text>
    </svg>`;
  }

  function renderMetalPage(metal) {
    renderHealthHeader();
    const root = document.getElementById("metal-root-" + metal);
    if (!root) return;
    const isGold = metal === "gold";
    const name = isGold ? "Gold" : "Silver";
    const cfg = state.metalsCfg[metal];
    const presets = isGold ? [100, 250, 500, 1000, 2000] : [500, 1000, 2000, 5000, 10000];

    if (!state.metalsMounted[metal]) {
      root.innerHTML = `
        <div id="m-hero-${metal}"></div>
        <div class="kpi-grid" id="m-kpis-${metal}"></div>

        <div class="metal-split">
          <div class="panel">
            <h3>Your ${name} Accumulation Planner <span class="muted" style="font-weight:400;">Saved in localStorage</span></h3>
            <div class="trade-form-grid" style="grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;">
              <div class="field">
                <label>Target Goal (grams)</label>
                <input type="number" min="1" step="10" class="mono" data-m-in="${metal}|targetG" value="${esc(cfg.targetG)}">
                <div class="preset-row">${presets.map(g => `<button type="button" class="tile" data-m-preset="${metal}|${g}">${g >= 1000 ? (g/1000)+"kg" : g+"g"}</button>`).join("")}</div>
              </div>
              <div class="field">
                <label>Current Holding (grams)</label>
                <input type="number" min="0" step="1" class="mono" data-m-in="${metal}|currentG" value="${esc(cfg.currentG)}">
                <div class="muted" style="font-size:10px;margin-top:4px;">Default 0 g · enter your existing ${name.toLowerCase()} weight</div>
              </div>
              <div class="field">
                <label>Avg Buy Price (₹/g) — Optional</label>
                <input type="number" min="0" step="1" class="mono" placeholder="Leave blank if 0 held" data-m-in="${metal}|avgPrice" value="${esc(cfg.avgPrice)}">
              </div>
              <div class="field">
                <label>Monthly SIP / Budget (₹)</label>
                <input type="number" min="500" step="1000" class="mono" data-m-in="${metal}|sipInr" value="${esc(cfg.sipInr)}">
              </div>
              <div class="field">
                <label>Price Basis</label>
                <select data-m-in="${metal}|priceMode">
                  <option value="landed" ${cfg.priceMode === "landed" ? "selected" : ""}>India Landed (Duty + GST)</option>
                  <option value="spot" ${cfg.priceMode === "spot" ? "selected" : ""}>Raw Spot (USD → INR)</option>
                  <option value="custom" ${cfg.priceMode === "custom" ? "selected" : ""}>Custom Dealer Rate (₹/g)</option>
                </select>
              </div>
              <div class="field">
                <label>Custom Dealer Rate (₹/g)</label>
                <input type="number" min="0" step="1" class="mono" placeholder="Used when Custom selected" data-m-in="${metal}|customRate" value="${esc(cfg.customRate)}">
              </div>
              <div class="field">
                <label>India Import Duty (%)</label>
                <input type="number" min="0" max="50" step="0.5" class="mono" data-m-in="${metal}|dutyPct" value="${esc(cfg.dutyPct)}">
              </div>
              <div class="field">
                <label>GST (%)</label>
                <input type="number" min="0" max="28" step="0.5" class="mono" data-m-in="${metal}|gstPct" value="${esc(cfg.gstPct)}">
              </div>
            </div>
          </div>
          <div class="panel" id="m-answer-${metal}"></div>
        </div>

        <div id="m-dynamic-${metal}"></div>`;
      state.metalsMounted[metal] = true;
    }
    updateMetalDynamic(metal);
  }

  function updateMetalDynamic(metal) {
    const isGold = metal === "gold";
    const name = isGold ? "Gold" : "Silver";
    const accent = isGold ? "#fbbf24" : "#e2e8f0";
    const data = getMetalsData();
    const m = data[metal] || {};
    const gsr = data.gsr || {};
    const macro = data.macro || {};
    const inrRate = (data.usd_inr && data.usd_inr.price) || (macro.inr && macro.inr.price) || 92.88;
    const cfg = state.metalsCfg[metal];

    const pxObj = metalInrPerGram(m.price_usd || 0, inrRate, cfg.dutyPct, cfg.gstPct, cfg.priceMode, cfg.customRate);
    const effRate = pxObj.eff || 0;
    const targetG = Math.max(0, Number(cfg.targetG) || 0);
    const currentG = Math.max(0, Number(cfg.currentG) || 0);
    const remG = Math.max(0, targetG - currentG);
    const progPct = targetG > 0 ? Math.min(100, (currentG / targetG) * 100) : 0;
    const avgBuy = Number(cfg.avgPrice) > 0 ? Number(cfg.avgPrice) : 0;
    const sipInr = Math.max(0, Number(cfg.sipInr) || 0);

    const curValInr = currentG * effRate;
    const remCostInr = remG * effRate;
    const remCostUsd = inrRate > 0 ? remCostInr / inrRate : 0;
    const curCostBasis = currentG * avgBuy;
    const unrealized = (currentG > 0 && avgBuy > 0) ? (curValInr - curCostBasis) : null;

    const acc = computeAccumulationScore(metal, m, gsr, macro);
    const recTrancheG = remG > 0 ? Math.max(isGold ? 1 : 10, Math.round(remG * (acc.tranchePct / 100))) : 0;
    const recTrancheInr = recTrancheG * effRate;
    const sipGramsMo = effRate > 0 ? sipInr / effRate : 0;
    const sipMonths = (remG > 0 && sipGramsMo > 0) ? Math.ceil(remG / sipGramsMo) : 0;
    const newBlendedAvg = (currentG > 0 && avgBuy > 0 && recTrancheG > 0)
      ? ((currentG * avgBuy + recTrancheG * effRate) / (currentG + recTrancheG))
      : effRate;

    const isLive = data.source === "live";
    const srcBadge = `<span class="metal-src-pill ${isLive ? "live" : "snap"}">${isLive ? "● LIVE FETCH" : "SNAPSHOT"}</span>`;
    const priceModeLbl = cfg.priceMode === "spot" ? "Raw Spot" : (cfg.priceMode === "custom" && Number(cfg.customRate) > 0 ? "Custom Dealer" : `Landed (${cfg.dutyPct}%+${cfg.gstPct}%)`);
    const sig = m.signal || {};
    const etf = m.etf || {};

    // Hero
    document.getElementById(`m-hero-${metal}`).innerHTML = `
      <div class="metal-hero ${metal}">
        <div>
          <h2><span class="metal-dot ${metal}" style="width:10px;height:10px;"></span>${name} Macro &amp; Accumulation Tracker ${srcBadge}</h2>
          <div class="dim" style="font-size:12px;">
            Spot <b class="mono">$${num(m.price_usd, 2)}/oz</b> (${pct(m.chg_1d)}) ·
            India <b>${priceModeLbl}</b>: <b class="mono" style="color:${accent};">₹${num(effRate, 2)}/g</b> ·
            Updated <span class="mono">${esc(data.updated_ist || "—")}</span> IST
          </div>
        </div>
        <div class="verdict-box">
          <span class="verdict-pill ${acc.cls}">${esc(acc.verdict)} · ${acc.total}/100</span>
          <div class="dim" style="font-size:11px;max-width:340px;">${esc(acc.summary)}</div>
        </div>
      </div>`;

    // 6-Col KPI Strip
    const gsrVal = gsr.current ?? 0;
    const gsrLabel = gsrVal >= 80 ? "Silver Cheap" : (gsrVal <= 60 ? "Gold Cheap" : "Balanced");
    const gsrCls = isGold ? (gsrVal <= 60 ? "pos" : gsrVal >= 80 ? "warn" : "dim") : (gsrVal >= 80 ? "pos" : gsrVal <= 60 ? "neg" : "dim");
    const bulkLbl = isGold ? "10g Est." : "1kg Est.";
    const bulkVal = isGold ? effRate * 10 : effRate * 1000;
    document.getElementById(`m-kpis-${metal}`).innerHTML = `
      <div class="kpi"><div class="kpi-label">Spot ${name} (COMEX)</div><div class="kpi-val" style="color:${accent};">$${num(m.price_usd, 2)}</div><div class="kpi-sub">1D <span class="${clsPnL(m.chg_1d)}">${pct(m.chg_1d)}</span> · 1M <span class="${clsPnL(m.chg_1m)}">${pct(m.chg_1m)}</span></div></div>
      <div class="kpi"><div class="kpi-label">India Rate (${priceModeLbl})</div><div class="kpi-val">₹${num(effRate, 2)}/g</div><div class="kpi-sub">${bulkLbl}: ${inr(bulkVal)}</div></div>
      <div class="kpi"><div class="kpi-label">Gold : Silver Ratio</div><div class="kpi-val ${gsrCls}">${gsrVal.toFixed(2)}×</div><div class="kpi-sub">${gsrLabel} · 1Y Avg ${gsr.avg_1y != null ? gsr.avg_1y.toFixed(1) : "—"}×</div></div>
      <div class="kpi"><div class="kpi-label">vs 52W High</div><div class="kpi-val ${clsPnL(m.dd_52w)}">${pct(m.dd_52w, 1)}</div><div class="kpi-sub">Range $${num(m.low_52w, 0)}–$${num(m.high_52w, 0)}</div></div>
      <div class="kpi"><div class="kpi-label">RSI(14) &amp; Signal</div><div class="kpi-val">${m.rsi14 != null ? m.rsi14.toFixed(1) : "—"} <span class="sig-pill ${sigClass(sig.s)}" style="vertical-align:middle;">${esc(sigText(sig.s))}</span></div><div class="kpi-sub">${esc(etf.ticker || "ETF")}: ₹${num(etf.price, 2)} (${esc(sigText(etf.s))})</div></div>
      <div class="kpi"><div class="kpi-label">Goal Progress</div><div class="kpi-val" style="color:${accent};">${progPct.toFixed(1)}%</div><div class="kpi-sub">${currentG.toLocaleString("en-IN")} / ${targetG.toLocaleString("en-IN")} g</div></div>`;

    // Direct Answers Panel
    document.getElementById(`m-answer-${metal}`).innerHTML = `
      <h3>Is It a Good Time? &amp; What Will It Cost Now?</h3>
      <div style="font-size:11.5px;" class="dim">
        <b>Progress to ${targetG.toLocaleString("en-IN")} g target:</b>
        <span class="mono" style="float:right;color:${accent};">${currentG.toLocaleString("en-IN")} g held · ${remG.toLocaleString("en-IN")} g left</span>
      </div>
      <div class="metal-prog-track"><div class="metal-prog-fill ${metal}" style="width:${progPct.toFixed(1)}%;"></div></div>
      <div class="metal-ans-grid">
        <div class="metal-ans-card">
          <div class="l">Current Holding Value</div>
          <div class="v">${inr(curValInr)}</div>
          <div class="s">${unrealized != null ? `P&amp;L: <b class="${clsPnL(unrealized)}">${inr(unrealized, true)}</b>` : (currentG === 0 ? "0 g currently held" : "Add Avg Buy for P&amp;L")}</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">Cost to Buy Remaining</div>
          <div class="v" style="color:${accent};">${inr(remCostInr)}</div>
          <div class="s">${remG.toLocaleString("en-IN")} g ≈ $${Math.round(remCostUsd).toLocaleString("en-IN")} USD</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">Suggested Tranche (${acc.tranchePct}%)</div>
          <div class="v pos">${inr(recTrancheInr)}</div>
          <div class="s">${recTrancheG.toLocaleString("en-IN")} g · New avg ₹${num(newBlendedAvg, 2)}/g</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">SIP Pace (${inr(sipInr)}/mo)</div>
          <div class="v">${num(sipGramsMo, isGold ? 2 : 1)} g/mo</div>
          <div class="s">${remG > 0 && sipMonths > 0 ? `Goal ETA: ~${sipMonths} mo (${(sipMonths/12).toFixed(1)} yrs)` : (remG === 0 ? "Goal reached!" : "Set monthly budget")}</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">3-Tier Dip Ladder</div>
          <div class="v" style="font-size:12px;">₹${num(effRate, 0)} / ${num(effRate*0.95, 0)} / ${num(effRate*0.9, 0)}</div>
          <div class="s">40% Now · 30% −5% · 30% −10%</div>
        </div>
        <div class="metal-ans-card">
          <div class="l">Volatility &amp; ATR</div>
          <div class="v">${m.volatility_30d != null ? m.volatility_30d.toFixed(1) + "%" : "—"}</div>
          <div class="s">Annualized · ATR ${m.atr_pct != null ? m.atr_pct.toFixed(2) + "%" : "—"}/day</div>
        </div>
      </div>`;

    // Scenario Table (for remaining grams, or 100g/1000g reference if goal already hit)
    const scenG = remG > 0 ? remG : targetG || 1000;
    const scenCost = scenG * effRate;
    const highUpsidePct = (m.high_52w && m.price_usd > 0) ? ((m.high_52w / m.price_usd) - 1) * 100 : 30;
    const scenarios = [
      { lbl: "Bear Case (−15%)", chg: -15 },
      { lbl: "Flat (0%)", chg: 0 },
      { lbl: "Base Case (+20%)", chg: 20 },
      { lbl: "Bull Case (+40%)", chg: 40 },
      { lbl: `52W High Rebound (${pct(highUpsidePct, 0)})`, chg: highUpsidePct },
    ];
    const lotSizes = isGold ? [1, 8, 10, 50, 100, 1000] : [10, 100, 250, 500, 1000, 5000];

    // Macro Drivers with correlation & impact badge
    const driverRow = (key, corr, inv) => {
      const d = macro[key];
      if (!d) return "";
      const c1m = d.chg_1m ?? 0;
      let imp = "neutral", impLbl = "NEUTRAL";
      if (Math.abs(c1m) >= 0.4) {
        const upIsGood = !inv;
        imp = (c1m > 0 ? upIsGood : !upIsGood) ? "tailwind" : "headwind";
        impLbl = imp === "tailwind" ? "TAILWIND" : "HEADWIND";
      }
      const hl = (metal === "silver" && key === "copper") ? "highlight-silver" : (metal === "gold" && (key === "dxy" || key === "us10y")) ? "highlight" : "";
      const valStr = d.price != null ? (d.unit === "₹" ? "₹" + num(d.price, 2) : d.unit === "$" ? "$" + num(d.price, 2) : d.unit === "%" ? num(d.price, 2) + "%" : d.unit === "$/lb" ? "$" + num(d.price, 2) : num(d.price, 2)) : "—";
      return `<div class="macro-card ${hl}">
        <div class="macro-head"><span>${esc(d.label)}</span><span class="imp-badge ${imp}">${impLbl}</span></div>
        <div class="macro-val">${valStr}</div>
        <div class="macro-sub"><span>1D <b class="${clsPnL(d.chg_1d)}">${pct(d.chg_1d, 2)}</b> · 1M <b class="${clsPnL(d.chg_1m)}">${pct(d.chg_1m, 1)}</b></span><span>${esc(corr)}</span></div>
      </div>`;
    };
    const macroCardsHtml = [
      driverRow("dxy", "Inverse vs USD", true),
      driverRow("us10y", "Inverse (opp. cost)", true),
      driverRow("inr", "+ for INR price", false),
      driverRow("crude", "Inflation proxy", false),
      driverRow("vix", "Fear / haven", false),
      driverRow("spx", "Risk-on alt.", true),
      driverRow("nifty", "India equity alt.", true),
      driverRow("copper", isGold ? "Growth proxy" : "Ind. demand +", false),
    ].join("");

    // GSR Pin (40 to 100 range)
    const gsrPinPct = Math.max(2, Math.min(98, ((gsrVal - 40) / (100 - 40)) * 100));

    // Factor Breakdown
    const factorsHtml = acc.factors.map(f => {
      const col = f.score >= 68 ? "var(--buy)" : f.score >= 48 ? "var(--warn)" : "var(--sell)";
      return `<div class="factor-row">
        <div><b>${esc(f.name)}</b><div class="muted" style="font-size:10px;">${Math.round(f.weight*100)}% wt</div></div>
        <div><div class="factor-bar-bg"><div class="factor-bar-fill" style="width:${f.score}%;background:${col};"></div></div><div class="muted" style="font-size:10px;margin-top:2px;">${esc(f.note)}</div></div>
        <div class="mono dim" style="text-align:right;font-size:10.5px;">${esc(f.reading)}</div>
        <div class="mono" style="text-align:right;font-weight:800;color:${col};">${f.score}</div>
      </div>`;
    }).join("");

    // News filter
    const allNews = (data.news && data.news[metal]) || [];
    const newsCats = ["All", ...new Set(allNews.map(n => n.cat).filter(Boolean))];
    const activeCat = state.metalsNewsCat[metal] || "All";
    const filtNews = activeCat === "All" ? allNews : allNews.filter(n => n.cat === activeCat);
    const newsTilesHtml = newsCats.map(c => `<button type="button" class="tile ${activeCat === c ? "active" : ""}" data-m-newscat="${metal}|${esc(c)}">${esc(c)}</button>`).join("");
    const newsCardsHtml = filtNews.map(n => {
      const titleHtml = n.url ? `<a href="${esc(n.url)}" target="_blank" rel="noopener noreferrer" style="color:var(--text);font-weight:700;">${esc(n.title)} ↗</a>` : `<b>${esc(n.title)}</b>`;
      return `<div class="news-card ${esc(n.sentiment || "neutral")}">
        <div class="news-meta">
          <span class="imp-badge ${esc(n.sentiment || "neutral")}">${esc((n.sentiment || "neutral").toUpperCase())}</span>
          <span>${esc(n.cat || "Macro")}</span> · <span>${esc(n.source || "News")}</span> · <span class="mono">${esc(n.date || "")}</span>
        </div>
        <div style="font-size:12.5px;line-height:1.35;">${titleHtml}</div>
        ${n.summary ? `<div class="dim" style="font-size:11.5px;">${esc(n.summary)}</div>` : ""}
      </div>`;
    }).join("");

    // Metal-specific suggestions & vehicles
    const suggs = isGold ? [
      { t: "1. Avoid Jewellery for Wealth Goals", b: "Jewellery carries 10–25% making charges plus wastage on resale. Use BIS Hallmarked 999 bars/coins, GOLDBEES.NS ETF, or SGB (secondary market) for your 1,000 g target." },
      { t: "2. Core SIP + Dip Reserve (70 / 30)", b: "Automate 70% via monthly SIP so you never mistime USD/INR or Fed pivots. Hold 30% in liquid cash to deploy only on −5% to −10% pullbacks or RSI < 38." },
      { t: "3. Watch the Gold-to-Silver Ratio", b: `At ${gsrVal.toFixed(1)}×, ${gsrVal >= 80 ? "silver is historically cheap vs gold — consider splitting new tranches toward silver until GSR cools below 65×." : gsrVal <= 60 ? "gold is cheap vs silver — tilt accumulation heavily toward gold." : "the ratio is balanced; keep a steady Gold-heavy core."}` },
      { t: "4. Portfolio Cap: 5–15% of Net Worth", b: "Gold is a currency hedge and drawdown buffer, not a compounding business. Cap total precious metals at 5–15% (e.g., 70% Gold / 30% Silver) to protect equity upside." },
      { t: "5. Track COMEX + USD/INR Separately", b: `A weak rupee (currently ₹${num(inrRate, 2)}) inflates Indian gold returns even when USD spot is flat. Always check both $/oz and ₹/g before adding aggressively.` },
      { t: "6. Use Signal's Live ETF Trigger", b: `GOLDBEES.NS is currently ₹${num(etf.price, 2)} with Signal verdict <b>${esc(sigText(etf.s))}</b> (B:${etf.bs ?? "—"}/S:${etf.ss ?? "—"}). Pair macro accumulation zones with daily BUY flips for cleaner entries.` },
    ] : [
      { t: "1. Respect Silver's 2–3× Volatility", b: `Silver's annualized volatility (${m.volatility_30d != null ? m.volatility_30d.toFixed(1) : "37"}%) is roughly double gold's. Never deploy a lump sum at once — stagger entries across 6–12+ tranches.` },
      { t: "2. Storage Bulk Warning (Use ETFs!)", b: "10 kg of physical silver takes major locker space and carries dealer buy-back spreads. Keep core exposure in SILVERBEES.NS ETF or FoF, and limit physical bars to smaller convenient sizes." },
      { t: "3. Exploit the GSR Rotation Rule", b: `With GSR at ${gsrVal.toFixed(1)}×, ${gsrVal >= 80 ? "silver is in its historically attractive zone (>80×). Consider accumulating silver on dips and rotating profits back into Gold if GSR falls under 60×." : "monitor GSR > 80× for aggressive entries and < 55× for profit rotation into Gold."}` },
      { t: "4. Track Industrial + Solar + Copper", b: "Unlike gold, 55%+ of silver demand is industrial (PV solar, EVs, electronics, AI hardware). Watch COMEX Copper momentum and solar thrifting trends alongside Fed yields." },
      { t: "5. Multi-Year Deficit ≠ Straight Line", b: "Even during structural supply deficits, tight liquidity and high real rates can trigger 30–60% drawdowns (like the 2026 pullback). Position size prudently and keep cash reserves." },
      { t: "6. Pair with Signal's SILVERBEES.NS Call", b: `SILVERBEES.NS is currently ₹${num(etf.price, 2)} with Signal verdict <b>${esc(sigText(etf.s))}</b> (B:${etf.bs ?? "—"}/S:${etf.ss ?? "—"}). Wait for RSI turning up or SELL score dropping when catching deep dips.` },
    ];

    const fundCard = isGold ? `
      <div class="panel" style="margin-bottom:8px;">
        <h3>Gold Structural Drivers &amp; Supply/Demand Snapshot</h3>
        <div class="metal-ans-grid" style="grid-template-columns:repeat(4,minmax(0,1fr));margin-top:0;">
          <div class="metal-ans-card"><div class="l">Central Bank Demand</div><div class="v pos">Structural Floor</div><div class="s">EM reserve diversification supports dips</div></div>
          <div class="metal-ans-card"><div class="l">India Customs + GST</div><div class="v warn">${cfg.dutyPct}% + ${cfg.gstPct}%</div><div class="s">Effective markup ~${(((1+cfg.dutyPct/100)*(1+cfg.gstPct/100)-1)*100).toFixed(1)}% over spot</div></div>
          <div class="metal-ans-card"><div class="l">1Y / 6M Return (USD)</div><div class="v ${clsPnL(m.chg_1y)}">${pct(m.chg_1y, 1)}</div><div class="s">6M: <b class="${clsPnL(m.chg_6m)}">${pct(m.chg_6m, 1)}</b> · 3M: <b class="${clsPnL(m.chg_3m)}">${pct(m.chg_3m, 1)}</b></div></div>
          <div class="metal-ans-card"><div class="l">COMEX Signal (1D)</div><div class="v"><span class="sig-pill ${sigClass(sig.s)}">${esc(sigText(sig.s))}</span></div><div class="s">B:${sig.bs ?? "—"} / S:${sig.ss ?? "—"} · ADX ${m.adx14 ?? "—"}</div></div>
        </div>
      </div>` : `
      <div class="panel" style="margin-bottom:8px;">
        <h3>Silver Industrial Fundamentals &amp; Supply Deficit Snapshot</h3>
        <div class="metal-ans-grid" style="grid-template-columns:repeat(4,minmax(0,1fr));margin-top:0;">
          <div class="metal-ans-card"><div class="l">Supply Balance (2026)</div><div class="v pos">6th Deficit Yr</div><div class="s">~35–46 Moz shortfall; byproduct mine supply</div></div>
          <div class="metal-ans-card"><div class="l">Industrial &amp; Solar Share</div><div class="v">~55%+ (~640 Moz)</div><div class="s">Thrifting cools PV paste; electronics grow</div></div>
          <div class="metal-ans-card"><div class="l">1Y / 6M Return (USD)</div><div class="v ${clsPnL(m.chg_1y)}">${pct(m.chg_1y, 1)}</div><div class="s">6M: <b class="${clsPnL(m.chg_6m)}">${pct(m.chg_6m, 1)}</b> · 3M: <b class="${clsPnL(m.chg_3m)}">${pct(m.chg_3m, 1)}</b></div></div>
          <div class="metal-ans-card"><div class="l">COMEX Signal (1D)</div><div class="v"><span class="sig-pill ${sigClass(sig.s)}">${esc(sigText(sig.s))}</span></div><div class="s">B:${sig.bs ?? "—"} / S:${sig.ss ?? "—"} · ADX ${m.adx14 ?? "—"}</div></div>
        </div>
      </div>`;

    const vehicleRows = isGold ? `
      <tr><td class="left"><b>GOLDBEES.NS ETF</b></td><td>99.5% LBMA</td><td class="pos">~0.8% ER (0% making)</td><td class="pos">Instant (NSE)</td><td class="pos">Demat (Free)</td><td class="left">Best core liquid vehicle for SIP &amp; dip buying</td></tr>
      <tr><td class="left"><b>Physical 999 Bars/Coins</b></td><td>99.9% BIS</td><td class="warn">2–5% spread + 3% GST</td><td class="warn">Dealer visit</td><td class="warn">Locker cost</td><td class="left">Emergency hedge; avoid jewellery (10–25% making)</td></tr>
      <tr><td class="left"><b>Gold Mutual Fund FoF</b></td><td>Tracks ETF</td><td class="dim">~0.5–1.0% ER</td><td class="pos">T+2 NAV</td><td class="pos">Free (no demat)</td><td class="left">Easy automated monthly SIP without brokerage</td></tr>
      <tr><td class="left"><b>SGB (Secondary Mkt)</b></td><td>Govt Sovereign</td><td class="pos">No GST + 2.5% coupon</td><td class="dim">Moderate (NSE)</td><td class="pos">Demat (Free)</td><td class="left">Tax-free maturity if held; check premium vs spot!</td></tr>
      <tr><td class="left"><b>Digital Gold Apps</b></td><td>99.9% vaulted</td><td class="neg">3–6% buy/sell spread</td><td class="pos">Instant</td><td class="warn">Unregulated</td><td class="left">Tiny amounts only; avoid for large 1,000g goals</td></tr>`
    : `
      <tr><td class="left"><b>SILVERBEES.NS ETF</b></td><td>99.9% LBMA</td><td class="pos">~0.5–0.7% ER (0% making)</td><td class="pos">Instant (NSE)</td><td class="pos">Demat (Free)</td><td class="left">Best core vehicle — avoids massive physical bulk</td></tr>
      <tr><td class="left"><b>Silver Mutual Fund FoF</b></td><td>Tracks ETF</td><td class="dim">~0.5–1.0% ER</td><td class="pos">T+2 NAV</td><td class="pos">Free (no demat)</td><td class="left">Hands-free monthly SIP averaging volatility</td></tr>
      <tr><td class="left"><b>Physical 999 Bars/Coins</b></td><td>99.9% BIS</td><td class="warn">4–8% spread + 3% GST</td><td class="warn">Dealer visit</td><td class="neg">High bulk/kg</td><td class="left">Keep only small fraction physical (e.g., 10–20%)</td></tr>
      <tr><td class="left"><b>Silver Futures (MCX)</b></td><td>Leveraged</td><td class="dim">Brokerage + rollover</td><td class="pos">Instant</td><td class="warn">Margin risk</td><td class="left">Short-term traders only — NOT for long-term goals</td></tr>
      <tr><td class="left"><b>Digital Silver Apps</b></td><td>99.9% vaulted</td><td class="neg">4–7% buy/sell spread</td><td class="pos">Instant</td><td class="warn">Unregulated</td><td class="left">Avoid high round-trip spread for accumulation</td></tr>`;

    document.getElementById(`m-dynamic-${metal}`).innerHTML = `
      <div class="guide-grid">
        <div class="panel">
          <h3>${name} 1-Year Price Trend (USD/oz) <span class="muted" style="font-weight:400;">SMA50 / SMA200</span></h3>
          <div class="chart-box" style="margin:0;">${buildMetalPriceSvg(m.history, m.sma50, m.sma200, accent, `${name} (${m.ticker || ""}) · Spot USD/oz`)}</div>
        </div>
        <div class="panel">
          <h3>Gold-to-Silver Ratio (GSR) History <span class="mono" style="color:${gsrVal >= 80 ? "var(--buy)" : gsrVal <= 60 ? "#fbbf24" : "var(--text-dim)"};">${gsrVal.toFixed(2)}× (${gsrLabel})</span></h3>
          <div class="chart-box" style="margin:0 0 8px;">${buildGsrSvg(gsr)}</div>
          <div style="font-size:10.5px;" class="muted">Relative Value Zone (40× → 100×):</div>
          <div class="gsr-zone-bar">
            <div class="gsr-z-gold" title="Gold cheap (<60×)"></div>
            <div class="gsr-z-mid" title="Neutral (60–80×)"></div>
            <div class="gsr-z-silver" title="Silver cheap (>80×)"></div>
            <div class="gsr-pin" style="left:${gsrPinPct.toFixed(1)}%;" title="Current GSR: ${gsrVal.toFixed(2)}×"></div>
          </div>
          <div style="display:flex;justify-content:space-between;font-size:10px;" class="muted">
            <span style="color:#fbbf24;">← Gold Cheap (&lt;60×)</span><span>Balanced (60–80×)</span><span class="pos">Silver Cheap (&gt;80×) →</span>
          </div>
        </div>
      </div>

      ${fundCard}

      <div class="guide-grid">
        <div class="panel">
          <h3>Future Value Scenarios (Buying ${scenG.toLocaleString("en-IN")} g Today @ ₹${num(effRate, 2)}/g)</h3>
          <div class="table-wrap" style="border:none;">
            <table class="ind-grid-table">
              <thead><tr><th class="left">Scenario</th><th class="right">Implied ₹/g</th><th class="right">Cost Today</th><th class="right">Projected Value</th><th class="right">Gain / Loss</th></tr></thead>
              <tbody>
                ${scenarios.map(sc => {
                  const p = effRate * (1 + sc.chg / 100);
                  const v = scenG * p;
                  const gl = v - scenCost;
                  return `<tr><td class="left"><b>${esc(sc.lbl)}</b></td><td class="right mono">₹${num(p, 2)}</td><td class="right mono dim">${inr(scenCost)}</td><td class="right mono"><b>${inr(v)}</b></td><td class="right mono ${clsPnL(gl)}">${inr(gl, true)}</td></tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
          <div style="margin-top:8px;font-size:11px;" class="muted">
            <b>Quick Lot Reference (${priceModeLbl}):</b>
            ${lotSizes.map(g => `<span class="mono" style="margin-left:8px;"><b>${g >= 1000 ? (g/1000)+"kg" : g+"g"}:</b> ${inr(g * effRate)}</span>`).join("")}
          </div>
        </div>
        <div class="panel">
          <h3>Accumulation Verdict Breakdown <span class="mono" style="font-size:12px;">Score: <b class="${acc.total >= 58 ? "pos" : acc.total >= 45 ? "warn" : "neg"}">${acc.total}/100</b></span></h3>
          ${factorsHtml}
        </div>
      </div>

      <div class="panel" style="margin-bottom:8px;">
        <h3>Macro Drivers &amp; Factors Affecting ${name} <span class="muted" style="font-weight:400;">Live cross-asset correlations</span></h3>
        <div class="macro-grid">${macroCardsHtml}</div>
      </div>

      <div class="panel" style="margin-bottom:8px;">
        <h3>Recent Macroeconomic News — ${name} <span class="muted" style="font-weight:400;">${allNews.length} stories</span></h3>
        <div class="tile-scroll" style="margin-bottom:8px;">${newsTilesHtml}</div>
        <div class="news-grid">${newsCardsHtml || `<div class="muted">No stories in this category.</div>`}</div>
      </div>

      <div class="panel">
        <h3>Smart Accumulation Suggestions &amp; Best Vehicles (India)</h3>
        <div class="sugg-grid">${suggs.map(s => `<div class="sugg-card"><b style="color:${accent};">${esc(s.t)}</b><div>${s.b}</div></div>`).join("")}</div>
        <div class="table-wrap" style="border:none;">
          <table class="ind-grid-table">
            <thead><tr><th class="left">Vehicle</th><th>Purity / Backing</th><th>Fees / Spread</th><th>Liquidity</th><th>Storage</th><th class="left">Best Use Case</th></tr></thead>
            <tbody>${vehicleRows}</tbody>
          </table>
        </div>
      </div>`;
  }

  // ---------------- PAGE 8: UPDATES JOURNAL (HARDCODED TIMELINE ONLY) ----------------
  const REPO_CHANGELOG = [
    { date: "2026-12-27", cat: "feat", title: "Gold & Silver Macro Accumulation Pages + Timeline-Only Updates Journal", body: "Added dedicated Gold and Silver pages with live Yahoo Finance metals/macro fetcher (GC=F, SI=F, INR=X, DXY, US 10Y yield, Crude, S&P 500, VIX, NIFTY 50, Copper, GOLDBEES.NS, SILVERBEES.NS), Gold-to-Silver Ratio history chart, 7-factor accumulation verdict score, interactive target-goal planner (default 1,000 g target / 0 g held), scenario valuation & dip ladder, filterable macro news, and vehicle comparison guide. Converted Updates Journal into a read-only hardcoded timeline with zero manual inputs.", files: "main.py, index.html" },
    { date: "2026-12-24", cat: "perf", title: "Fast 30-Min Incremental Tail Fetch", body: "During intraday 30m scans (RUN_MODE=scan), 30m now fetches only period='1d' (today's closed bars) and merges into the parquet cache; 1h fetches '2d'; and 1d skips redundant Yahoo downloads mid-session until after 15:35 IST close.", files: "main.py, .github/workflows/scan_30min.yml" },
    { date: "2026-12-24", cat: "ops", title: "Backtest Backup Snapshots + 30-Day Artifact Archive", body: "Before Backtest_Scan.yml overwrites bt_summary.json / bt_trades, it saves timestamped copies of index.html & bt_summary.json into backups/ (retaining newest 5 in git) and uploads a 30-day GitHub Actions artifact.", files: ".github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-24", cat: "feat", title: "Cost/Slippage %, ATR(14) & Supertrend Trailing Stops + Risk Sizing", body: "Added round-trip Cost/RT % deduction across Page 2 KPIs, TF strip, summary table, and trade viewer; added SL_ATR_MULT (e.g. 2x ATR) and SL_USE_SUPERTREND trailing stops to main.py; added 1% risk-based position size helper inside Page 1 trade panel.", files: "main.py, index.html, .github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-24", cat: "ops", title: "NSE Market-Holiday Calendar & Watchlist / Multi-TF Telegram Rules", body: "Added nse_holidays.json (2026–2027) so scheduled scans skip cleanly on holidays (zero wasted Actions minutes or false overdue alerts). Added Page 1 ★ Watchlist (localStorage + Export watchlist.txt) and ALERT_RULE filtering (all | confluence | watchlist | best_tf) for Telegram.", files: "nse_holidays.json, main.py, index.html, .github/workflows/scan_30min.yml" },
    { date: "2026-12-24", cat: "feat", title: "Updates Journal Page Added", body: "Added dedicated changelog page inside the dashboard to document repository milestones, upgrades, fixes, and workflow changes.", files: "main.py, index.html" },
    { date: "2026-12-24", cat: "feat", title: "Tile-Based Filters, Uniform TF Cells, Live Score Steppers & How It Works Guide", body: "Removed top alert banners above data tables; replaced all filter dropdowns with clickable tile filters; unified all 7 timeframes to the compact pill+history format; added Min BUY/SELL score steppers with live recomputation; added Stop-Loss simulator + Page 5 SVG Guide.", files: "main.py, index.html, .github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-24", cat: "fix", title: "Scan Schedule Buffer, Cache Retention & Health Diagnostics Modal", body: "Shifted scan_30min.yml close run from 15:30 to 15:40 IST (past drop_open_bar's 15:35 cutoff), added +2 min bar-publish buffer, kept 3 newest caches, added structured health telemetry + throttled Telegram error alerts, and built clickable Diagnostics modal.", files: "main.py, index.html, .github/workflows/scan_30min.yml, .github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-22", cat: "feat", title: "Per-Trade Backtest Audit Files (bt_trades/<TICKER>.json) & Equity Curve", body: "Exported every individual backtest trade (timestamps, prices, scores, 8 entry/exit indicators, RSI/ADX, bars held) to lazy-loaded per-ticker JSON files with full-screen modal, indicator audit diff, SVG equity curve, and CSV export.", files: "main.py, index.html, bt_trades/, .github/workflows/Backtest_Scan.yml" },
    { date: "2026-12-21", cat: "feat", title: "Multi-Timeframe Static Dashboard & Backtest Engine", body: "Transformed single-table screener into a dark-mode GitHub Pages SPA covering 7 timeframes (30m–1M), 6-month virtual portfolio backtest, 500-stock universe browser, and localStorage trade journal with JSON export/import.", files: "main.py, index.html" },
  ];

  function renderChangelog() {
    renderHealthHeader();
    document.getElementById("cl-timeline").innerHTML = REPO_CHANGELOG.map(e => `
      <div class="cl-item">
        <div class="cl-date-col">${esc(e.date)}</div>
        <span class="cl-dot ${esc(e.cat)}"></span>
        <div class="cl-entry c-${esc(e.cat)}">
          <div class="cl-head">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span class="cl-badge ${esc(e.cat)}">${esc(e.cat)}</span>
              <b>${esc(e.title)}</b>
            </div>
          </div>
          <div class="dim" style="font-size:12px;">${esc(e.body)}</div>
          <div class="cl-files">Files: ${esc(e.files)}</div>
        </div>
      </div>`).join("");
  }

  // ---------------- PAGE 5: INTERACTIVE GUIDE SIMULATOR ----------------
  function renderGuideSim() {
    renderHealthHeader();
    const g = state.guideSim;
    let rawB = 0, rawS = 0;
    document.getElementById("guide-sim-inds").innerHTML = IND_NAMES.map((name, i) => {
      const st = g.inds[i];
      if (st === "B") rawB++; else if (st === "S") rawS++;
      const lbl = st === "B" ? "BUY +1" : st === "S" ? "SELL +1" : "NONE 0";
      return `<button type="button" class="sim-ind-btn s-${st}" data-gsim-idx="${i}"><b>${esc(name)}</b><span class="mono ${st === "B" ? "pos" : st === "S" ? "neg" : "muted"}" style="font-size:11px;font-weight:700;">${lbl}</span></button>`;
    }).join("");
    const bs = Math.min(5, rawB), ss = Math.min(5, rawS);
    const sig = (bs >= g.mb && bs > ss) ? "B" : (ss >= g.ms && ss > bs) ? "S" : "N";
    document.getElementById("gsim-mb-lbl").textContent = g.mb;
    document.getElementById("gsim-ms-lbl").textContent = g.ms;
    document.getElementById("guide-sim-out").innerHTML = `
      <div class="mono" style="font-size:12px;">BUY <b class="pos">${bs}</b> (raw ${rawB}) &nbsp;|&nbsp; SELL <b class="neg">${ss}</b> (raw ${rawS})</div>
      <div style="margin-top:4px;"><span class="sig-pill ${sigClass(sig)}" style="font-size:13px;padding:4px 12px;">${sigText(sig)}</span></div>`;
  }

  // ---------------- Modal ----------------
  function openTradeModal(tr, defaultTicker = "") {
    const isEdit = !!tr;
    document.getElementById("modal-title").textContent = isEdit ? `Edit Trade — ${tr.ticker}` : "Log Manual Trade";
    document.getElementById("m-id").value = isEdit ? tr.id : "";
    document.getElementById("m-ticker").value = isEdit ? tr.ticker : defaultTicker;
    document.getElementById("m-tf").value = isEdit ? (tr.tf || "1D") : (state.prefs.focusTf === "BEST" ? (defaultTicker && LIVE_MAP.has(defaultTicker) ? focusTfForRow(LIVE_MAP.get(defaultTicker), "BEST") : "1D") : state.prefs.focusTf);
    document.getElementById("m-side").value = isEdit ? (tr.side || "BUY") : "BUY";
    document.getElementById("m-edate").value = isEdit ? (tr.entryDate || todayStr()) : todayStr();
    const defPrice = isEdit ? tr.entryPrice : (defaultTicker ? (liveClose(defaultTicker) || "") : "");
    document.getElementById("m-eprice").value = defPrice;
    document.getElementById("m-qty").value = isEdit ? tr.qty : (defPrice ? Math.max(1, Math.floor(state.alloc / defPrice)) : 10);
    document.getElementById("m-sl").value = isEdit && tr.stopLoss != null ? tr.stopLoss : "";
    document.getElementById("m-tgt").value = isEdit && tr.targetPrice != null ? tr.targetPrice : "";
    document.getElementById("m-exited").checked = isEdit ? !!tr.isExited : false;
    document.getElementById("m-xsig").value = isEdit ? (tr.exitSignal || "SELL") : "SELL";
    document.getElementById("m-xdate").value = isEdit ? (tr.exitDate || todayStr()) : todayStr();
    document.getElementById("m-xprice").value = isEdit && tr.exitPrice != null ? tr.exitPrice : "";
    document.getElementById("m-charges").value = isEdit ? (tr.charges || 0) : 0;
    document.getElementById("m-notes").value = isEdit ? (tr.notes || "") : "";
    syncModalExitFields();
    document.getElementById("trade-modal").classList.add("open");
  }
  function syncModalExitFields() { const show = document.getElementById("m-exited").checked; document.querySelectorAll(".m-exit-field").forEach(el => el.style.opacity = show ? "1" : "0.4"); }
  function closeTradeModal() { document.getElementById("trade-modal").classList.remove("open"); }

  // ---------------- Event Wiring ----------------
  document.querySelectorAll("nav.tabs button").forEach(b => b.addEventListener("click", () => switchPage(b.dataset.page)));
  document.getElementById("sc-search").addEventListener("input", () => { state.sc.page = 1; renderScreener(); });
  document.getElementById("bt-search").addEventListener("input", () => { state.bt.page = 1; renderBacktest(); });
  document.getElementById("uni-search").addEventListener("input", () => { state.uni.page = 1; renderUniverse(); });
  document.getElementById("tr-search").addEventListener("input", renderTrades);
  document.getElementById("bt-alloc").addEventListener("input", e => { const v = parseFloat(e.target.value); if (!isNaN(v) && v > 0) { saveAlloc(v); renderBacktest(); } });

  // Live Score Threshold Steppers (Page 1)
  const bumpScore = (k, d) => { state.scoreCfg[k] = Math.min(5, Math.max(1, state.scoreCfg[k] + d)); saveScoreCfg(); state.sc.page = 1; renderScreener(); };
  document.getElementById("sc-buy-dec").addEventListener("click", () => bumpScore("minBuy", -1));
  document.getElementById("sc-buy-inc").addEventListener("click", () => bumpScore("minBuy", 1));
  document.getElementById("sc-sell-dec").addEventListener("click", () => bumpScore("minSell", -1));
  document.getElementById("sc-sell-inc").addEventListener("click", () => bumpScore("minSell", 1));
  document.getElementById("sc-score-reset").addEventListener("click", () => { state.scoreCfg = { minBuy: DEF_MIN_BUY, minSell: DEF_MIN_SELL }; saveScoreCfg(); renderScreener(); });

  // Guide Simulator sliders
  document.getElementById("gsim-mb").addEventListener("input", e => { state.guideSim.mb = parseInt(e.target.value, 10); renderGuideSim(); });
  document.getElementById("gsim-ms").addEventListener("input", e => { state.guideSim.ms = parseInt(e.target.value, 10); renderGuideSim(); });

  // Modals & Trade Journal actions
  document.getElementById("tr-add-btn").addEventListener("click", () => openTradeModal(null));
  document.getElementById("m-exited").addEventListener("change", syncModalExitFields);
  document.getElementById("m-cancel").addEventListener("click", closeTradeModal);
  document.getElementById("trade-modal").addEventListener("click", e => { if (e.target.id === "trade-modal") closeTradeModal(); });
  document.getElementById("bt-modal-close").addEventListener("click", () => { state.btModal = null; document.getElementById("bt-trades-modal").classList.remove("open"); });
  document.getElementById("bt-trades-modal").addEventListener("click", e => { if (e.target.id === "bt-trades-modal") { state.btModal = null; document.getElementById("bt-trades-modal").classList.remove("open"); } });
  document.getElementById("health-pill").addEventListener("click", openHealthModal);
  document.getElementById("health-modal-close").addEventListener("click", () => document.getElementById("health-modal").classList.remove("open"));
  document.getElementById("health-modal").addEventListener("click", e => { if (e.target.id === "health-modal") document.getElementById("health-modal").classList.remove("open"); });
  document.getElementById("health-copy-btn").addEventListener("click", () => {
    const h = computeHealthReport();
    const lines = [`Signal Diagnostics (${h.status.toUpperCase()})`, `Scan: ${META.updated_ist || "N/A"} IST | Market: ${h.market.label} | Backtest: ${META.bt_updated || "N/A"} IST`, ...h.issues.map(i => `- [${i.severity.toUpperCase()}] ${i.title}: ${i.detail} | Fix: ${i.fix}`)];
    if (navigator.clipboard) navigator.clipboard.writeText(lines.join("\n")).then(() => alert("Diagnostic report copied."));
  });
  document.getElementById("bt-edge-btn").addEventListener("click", () => { state.bt.edgeOnly = !state.bt.edgeOnly; state.bt.page = 1; renderBacktest(); });
  document.getElementById("sc-wl-export").addEventListener("click", () => {
    if (!state.watchlist.size) { alert("Star some stocks on Page 1 first!"); return; }
    const blob = new Blob([[...state.watchlist].sort().join("\n") + "\n"], { type: "text/plain" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "watchlist.txt"; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 500);
  });

  // Live Metal Planner inputs (no focus loss — updates dynamic containers only)
  document.addEventListener("input", e => {
    const inp = e.target.closest("[data-m-in]");
    if (!inp || inp.tagName === "SELECT") return;
    const [metal, field] = inp.dataset.mIn.split("|");
    state.metalsCfg[metal][field] = inp.value;
    saveMetalsCfg();
    updateMetalDynamic(metal);
  });
  document.addEventListener("change", e => {
    const sel = e.target.closest("select[data-m-in]");
    if (!sel) return;
    const [metal, field] = sel.dataset.mIn.split("|");
    state.metalsCfg[metal][field] = sel.value;
    saveMetalsCfg();
    updateMetalDynamic(metal);
  });

  document.getElementById("modal-form").addEventListener("submit", e => {
    e.preventDefault();
    const id = document.getElementById("m-id").value;
    let ticker = document.getElementById("m-ticker").value.trim().toUpperCase();
    if (ticker && !ticker.includes(".") && !ticker.startsWith("^")) ticker += ".NS";
    const exited = document.getElementById("m-exited").checked;
    const xpriceRaw = document.getElementById("m-xprice").value;
    const slRaw = document.getElementById("m-sl").value, tgtRaw = document.getElementById("m-tgt").value;
    const obj = {
      id: id || ("tr_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6)),
      ticker, tf: document.getElementById("m-tf").value,
      side: document.getElementById("m-side").value, entrySignal: document.getElementById("m-side").value,
      entryDate: document.getElementById("m-edate").value || todayStr(),
      entryPrice: Number(document.getElementById("m-eprice").value) || 0,
      qty: Math.max(1, parseInt(document.getElementById("m-qty").value, 10) || 1),
      stopLoss: slRaw !== "" ? Number(slRaw) : null,
      targetPrice: tgtRaw !== "" ? Number(tgtRaw) : null,
      isExited: exited, exitSignal: document.getElementById("m-xsig").value,
      exitDate: exited ? (document.getElementById("m-xdate").value || todayStr()) : "",
      exitPrice: exited ? (xpriceRaw !== "" ? Number(xpriceRaw) : (liveClose(ticker) || Number(document.getElementById("m-eprice").value))) : null,
      charges: Math.max(0, Number(document.getElementById("m-charges").value) || 0),
      notes: document.getElementById("m-notes").value.trim(), updatedAt: new Date().toISOString(),
    };
    const idx = state.trades.findIndex(t => t.id === obj.id);
    if (idx >= 0) { obj.createdAt = state.trades[idx].createdAt; state.trades[idx] = obj; }
    else { obj.createdAt = obj.updatedAt; state.trades.push(obj); }
    saveTrades(); closeTradeModal(); renderActivePage();
  });

  document.getElementById("tr-export-btn").addEventListener("click", () => {
    const payload = { version: 1, exportedAt: new Date().toISOString(), alloc: state.alloc, trades: state.trades };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `signal-trades-${todayStr()}.json`; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 500);
  });
  document.getElementById("tr-import-file").addEventListener("change", e => {
    const file = e.target.files && e.target.files[0]; if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const parsed = JSON.parse(String(reader.result));
        const incoming = Array.isArray(parsed) ? parsed : (Array.isArray(parsed.trades) ? parsed.trades : null);
        if (!incoming) throw new Error("Expected a trades JSON array or export file.");
        const merge = state.trades.length ? confirm("OK = MERGE with existing trades, Cancel = REPLACE all.") : false;
        if (merge) {
          const byId = new Map(state.trades.map(t => [t.id, t]));
          for (const t of incoming) { if (t && t.ticker) { const id = t.id || ("tr_" + Math.random().toString(36).slice(2)); byId.set(id, { ...t, id }); } }
          state.trades = [...byId.values()];
        } else state.trades = incoming.filter(t => t && t.ticker);
        if (parsed && parsed.alloc > 0) { saveAlloc(Number(parsed.alloc)); document.getElementById("bt-alloc").value = state.alloc; }
        saveTrades(); renderActivePage();
      } catch (err) { alert("Import failed: " + err.message); }
      e.target.value = "";
    };
    reader.readAsText(file);
  });
  document.getElementById("tr-clear-btn").addEventListener("click", () => {
    if (state.trades.length && confirm(`Delete all ${state.trades.length} logged trades?`)) { state.trades = []; saveTrades(); renderActivePage(); }
  });

  // Delegated clicks (all tile filters, cross-links, drilldowns, guide simulator)
  document.addEventListener("click", e => {
    const el = sel => e.target.closest(sel);
    let m;
    if ((m = el("[data-sc-cap]"))) { state.sc.cap = m.dataset.scCap; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-tf]"))) { state.prefs.focusTf = m.dataset.scTf; savePrefs(); state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-sig]"))) { state.sc.sig = m.dataset.scSig; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-chip]"))) { state.sc.sig = state.sc.sig === m.dataset.scChip ? "" : m.dataset.scChip; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-view]"))) { state.prefs.viewMode = m.dataset.scView; savePrefs(); renderScreener(); return; }
    if ((m = el("[data-sc-size]"))) { state.sc.size = parseInt(m.dataset.scSize, 10) || 50; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-sec]"))) { state.sc.sector = m.dataset.scSec; state.sc.page = 1; renderScreener(); return; }
    if ((m = el("[data-sc-breadth]"))) { state.prefs.focusTf = m.dataset.scBreadth; savePrefs(); state.sc.page = 1; renderScreener(); return; }

    if ((m = el("[data-wl-toggle]"))) { const tk = m.dataset.wlToggle; if (state.watchlist.has(tk)) state.watchlist.delete(tk); else state.watchlist.add(tk); saveWatchlist(); renderScreener(); return; }
    if ((m = el("[data-m-preset]"))) {
      const [metal, gStr] = m.dataset.mPreset.split("|");
      state.metalsCfg[metal].targetG = Number(gStr) || 1000;
      saveMetalsCfg();
      const inp = document.querySelector(`[data-m-in="${metal}|targetG"]`);
      if (inp) inp.value = state.metalsCfg[metal].targetG;
      updateMetalDynamic(metal);
      return;
    }
    if ((m = el("[data-m-newscat]"))) {
      const [metal, cat] = m.dataset.mNewscat.split("|");
      state.metalsNewsCat[metal] = cat;
      updateMetalDynamic(metal);
      return;
    }
    if ((m = el("[data-bt-cost]"))) { state.btSl.costPct = Number(m.dataset.btCost) || 0; saveBtSl(); renderBacktest(); return; }
    if ((m = el("[data-bt-sl]"))) { state.btSl.fixedSl = Number(m.dataset.btSl) || 0; saveBtSl(); renderBacktest(); return; }
    if ((m = el("[data-bt-hold]"))) { state.btSl.minHold = parseInt(m.dataset.btHold, 10) || 0; saveBtSl(); renderBacktest(); return; }
    if ((m = el("[data-bt-cd]"))) { state.btSl.cooldown = parseInt(m.dataset.btCd, 10) || 0; saveBtSl(); renderBacktest(); return; }
    if ((m = el("[data-bt-tf]"))) { state.bt.tf = m.dataset.btTf; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-cap]"))) { state.bt.cap = m.dataset.btCap; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-sort]"))) { state.bt.sort = m.dataset.btSort; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-size]"))) { state.bt.size = parseInt(m.dataset.btSize, 10) || 50; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-sec]"))) { state.bt.sector = state.bt.sector === m.dataset.btSec ? "" : m.dataset.btSec; state.bt.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bt-card]"))) { state.bt.tf = state.bt.tf === m.dataset.btCard ? "BEST" : m.dataset.btCard; state.bt.page = 1; renderBacktest(); return; }

    if ((m = el("[data-uni-cap]"))) { state.uni.cap = m.dataset.uniCap; state.uni.page = 1; renderUniverse(); return; }
    if ((m = el("[data-uni-gate]"))) { state.uni.gate = m.dataset.uniGate; state.uni.page = 1; renderUniverse(); return; }
    if ((m = el("[data-uni-size]"))) { state.uni.size = parseInt(m.dataset.uniSize, 10) || 50; state.uni.page = 1; renderUniverse(); return; }
    if ((m = el("[data-uni-sec]"))) { state.uni.sector = m.dataset.uniSec; state.uni.page = 1; renderUniverse(); return; }

    if ((m = el("[data-tr-status]"))) { state.tr.status = m.dataset.trStatus; renderTrades(); return; }
    if ((m = el("[data-tr-tf]"))) { state.tr.tf = m.dataset.trTf; renderTrades(); return; }

    if ((m = el("[data-gsim-idx]"))) {
      const i = parseInt(m.dataset.gsimIdx, 10);
      const cur = state.guideSim.inds[i];
      state.guideSim.inds[i] = cur === "B" ? "N" : (cur === "N" ? "S" : "B");
      renderGuideSim(); return;
    }

    if ((m = el("[data-jump-bt]"))) {
      const [tk, tf] = m.dataset.jumpBt.split("|");
      document.getElementById("bt-search").value = tk;
      state.bt.sector = ""; state.bt.cap = ""; state.bt.edgeOnly = false;
      state.bt.tf = tf || "BEST"; state.bt.page = 1;
      switchPage("backtest"); return;
    }
    if ((m = el("[data-jump-sc]"))) {
      document.getElementById("sc-search").value = m.dataset.jumpSc;
      state.sc.sig = ""; state.sc.sector = ""; state.sc.cap = ""; state.sc.page = 1;
      state.expandedSc.add(m.dataset.jumpSc);
      switchPage("screener"); return;
    }
    if ((m = el("[data-pg]")) && !m.disabled) {
      const k = m.dataset.pg; state[k].page = parseInt(m.dataset.val, 10);
      if (k === "sc") renderScreener(); else if (k === "bt") renderBacktest(); else if (k === "uni") renderUniverse();
      return;
    }
    if ((m = el("[data-sc-sort]"))) {
      const k = m.dataset.scSort;
      state.sc.dir = state.sc.sort === k ? (state.sc.dir === "a" ? "d" : "a") : (k === "t" || k === "sig" ? "a" : "d");
      state.sc.sort = k; renderScreener(); return;
    }
    if ((m = el("[data-uni-sort]"))) {
      const k = m.dataset.uniSort;
      state.uni.dir = state.uni.sort === k ? (state.uni.dir === "a" ? "d" : "a") : (k === "t" || k === "n" || k === "sec" ? "a" : "d");
      state.uni.sort = k; renderUniverse(); return;
    }
    if ((m = el("[data-exp-sc]"))) { const t = m.dataset.expSc; if (state.expandedSc.has(t)) state.expandedSc.delete(t); else state.expandedSc.add(t); renderScreener(); return; }
    if ((m = el("[data-exp-bt]"))) { const k = m.dataset.expBt; if (state.expandedBt.has(k)) state.expandedBt.delete(k); else { state.expandedBt.add(k); ensureBtTradesLoaded(k.split("|")[0]); } renderBacktest(); return; }
    if ((m = el("[data-open-bt-tf]"))) { const p = m.dataset.openBtTf.split("|"); state.expandedBt.add(p.slice(2).join("|")); state.selectedBtTf[p.slice(2).join("|")] = p[1]; ensureBtTradesLoaded(p[0]); renderBacktest(); return; }
    if ((m = el("[data-select-bt-tf]"))) { const p = m.dataset.selectBtTf.split("|"), tfId = p.pop(), rk = p.join("|"); state.selectedBtTf[rk] = state.selectedBtTf[rk] === tfId ? null : tfId; if (state.selectedBtTf[rk]) ensureBtTradesLoaded(rk.split("|")[0]); renderBacktest(); return; }
    if ((m = el("[data-bttr-filter]"))) { const [tk, tf, f] = m.dataset.bttrFilter.split("|"); const ui = getBtTradeUi(tk, tf); ui.filter = f; ui.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bttr-size]"))) { const [tk, tf, sz] = m.dataset.bttrSize.split("|"); const ui = getBtTradeUi(tk, tf); ui.size = parseInt(sz, 10) || 50; ui.page = 1; renderBacktest(); return; }
    if ((m = el("[data-bttr-sort]"))) { const [tk, tf, c] = m.dataset.bttrSort.split("|"); const ui = getBtTradeUi(tk, tf); ui.dir = ui.sort === c ? (ui.dir === "a" ? "d" : "a") : (c === "idx" || c === "inTs" || c === "outTs" ? "a" : "d"); ui.sort = c; renderBacktest(); return; }
    if ((m = el("[data-bttr-pg]")) && !m.disabled) { const [tk, tf, p] = m.dataset.bttrPg.split("|"); getBtTradeUi(tk, tf).page = parseInt(p, 10) || 1; renderBacktest(); return; }
    if ((m = el("[data-bttr-modal]"))) { const [tk, tf] = m.dataset.bttrModal.split("|"); state.btModal = { ticker: tk, tf }; document.getElementById("bt-modal-title").textContent = `Full Backtest Trade Log — ${tk} (${tf})`; document.getElementById("bt-modal-body").innerHTML = renderBtTradesPanel(tk, tf, true); document.getElementById("bt-trades-modal").classList.add("open"); return; }
    if ((m = el("[data-bttr-csv]"))) { const [tk, tf] = m.dataset.bttrCsv.split("|"); exportBtTradesCsv(tk, tf); return; }
    if ((m = el("[data-bttr-exp]"))) { const [tk, tf, i] = m.dataset.bttrExp.split("|"); const ui = getBtTradeUi(tk, tf), idx = parseInt(i, 10); if (ui.expRows.has(idx)) ui.expRows.delete(idx); else ui.expRows.add(idx); renderBacktest(); return; }
    if ((m = el("[data-new-trade]"))) { const tk = m.dataset.newTrade; const r = LIVE_MAP.get(tk); state.trades.push(newTradeObj(tk, r ? focusTfForRow(r, state.prefs.focusTf) : "1D", liveClose(tk))); state.expandedSc.add(tk); saveTrades(); renderScreener(); return; }
    if ((m = el("[data-edit-trade]"))) { const tr = state.trades.find(t => t.id === m.dataset.editTrade); if (tr) openTradeModal(tr); return; }
    if ((m = el("[data-del-trade]"))) { const tr = state.trades.find(t => t.id === m.dataset.delTrade); if (tr && confirm(`Delete trade for ${tr.ticker}?`)) { state.trades = state.trades.filter(t => t.id !== tr.id); saveTrades(); renderActivePage(); } return; }
  });

  document.addEventListener("change", e => {
    const tgl = e.target.closest("[data-tr-toggle]");
    if (tgl) {
      const tk = tgl.dataset.trToggle;
      if (tgl.checked) { const r = LIVE_MAP.get(tk); state.trades.push(newTradeObj(tk, r ? focusTfForRow(r, state.prefs.focusTf) : "1D", liveClose(tk))); state.expandedSc.add(tk); saveTrades(); }
      else {
        const active = state.trades.find(t => t.ticker === tk && !t.isExited);
        if (active && confirm(`Close active trade on ${tk} @ ₹${num(liveClose(tk))}?`)) {
          active.isExited = true; active.exitPrice = Number((liveClose(tk) ?? active.entryPrice).toFixed(2));
          active.exitDate = todayStr(); active.updatedAt = new Date().toISOString(); saveTrades();
        }
      }
      renderScreener(); return;
    }
    const fld = e.target.closest("[data-tf-id]");
    if (fld) {
      const tr = state.trades.find(t => t.id === fld.dataset.tfId); if (!tr) return;
      const k = fld.dataset.field;
      if (k === "isExited") { tr.isExited = fld.checked; if (tr.isExited && (tr.exitPrice == null || tr.exitPrice === "")) { tr.exitPrice = Number((liveClose(tr.ticker) ?? tr.entryPrice).toFixed(2)); tr.exitDate = tr.exitDate || todayStr(); } }
      else if (k === "_cap") { const v = Math.max(0, Number(fld.value) || 0); if (tr.entryPrice > 0) tr.qty = Math.max(1, Math.round(v / tr.entryPrice)); }
      else if (k === "stopLoss" || k === "targetPrice") tr[k] = fld.value !== "" ? Math.max(0, Number(fld.value) || 0) : null;
      else if (k === "entryPrice" || k === "exitPrice" || k === "charges") tr[k] = Math.max(0, Number(fld.value) || 0);
      else if (k === "qty") tr.qty = Math.max(1, parseInt(fld.value, 10) || 1);
      else tr[k] = fld.value;
      tr.updatedAt = new Date().toISOString(); saveTrades(); renderScreener();
    }
  });

  // Lazy-load bt_summary.json
  function loadBtSummary() {
    if (Object.keys(D.backtest || {}).length || !META.bt_summary_file) return;
    BT_SUMMARY_STATE.status = "loading";
    fetch(`${META.bt_summary_file}?_=${Date.now()}`)
      .then(res => { if (!res.ok) throw new Error(`HTTP ${res.status}`); return res.json(); })
      .then(j => { D.backtest = (j && j.backtest) || {}; META.bt_updated = (j && j.updated_ist) || ""; META.bt_health = (j && j.health) || null; BT_SUMMARY_STATE.status = "ok"; renderHealthHeader(); renderActivePage(); })
      .catch(err => { BT_SUMMARY_STATE.status = "error"; BT_SUMMARY_STATE.err = err.message || String(err); renderHealthHeader(); renderActivePage(); });
  }

  initSelectors();
  renderHealthHeader();
  loadBtSummary();
  const h = (location.hash || "").replace("#", "");
  switchPage(["screener","backtest","universe","gold","silver","trades","guide","changelog"].includes(h) ? h : "screener");
})();
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------------
# 7. Main Orchestrator
# ----------------------------------------------------------------------------
def build_payload(
    tickers: list[str],
    universe_rows: list[dict[str, Any]],
    universe_lookup: dict[str, dict[str, Any]],
    tf_frames: dict[str, dict[str, pd.DataFrame]],
    failed: list[str],
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, dict[str, list[list[Any]]]]]:
    """Run signal engine (DO_SCAN) and/or backtest (DO_BACKTEST) across all tickers and timeframes."""
    screener_rows: list[dict[str, Any]] = []
    backtest_map: dict[str, dict[str, list[Any]]] = {}
    bt_trades_all: dict[str, dict[str, list[list[Any]]]] = {}
    alert_results: list[dict[str, Any]] = []

    for t in tickers:
        tf_summary: dict[str, Any] = {}
        bt_per_tf: dict[str, list[Any]] = {}
        bt_trades_per_tf: dict[str, list[list[Any]]] = {}
        latest_close: float | None = None
        latest_chg: float | None = None
        got_any = False

        for tdef in TIMEFRAMES:
            tf_id = tdef["id"]
            df = tf_frames.get(tf_id, {}).get(t)
            if df is None or len(df) < tdef["min_bars"]:
                continue
            try:
                sig = compute_signals(df)
                got_any = True
                if DO_SCAN:
                    tf_summary[tf_id] = compact_tf_summary(sig, tf_id)
                    if tf_id == ALERT_TIMEFRAME:
                        alert_results.append(summarize_for_telegram(t, sig))
                if DO_BACKTEST:
                    bt_sum, bt_tr = backtest_signals(sig, tf_id, months=BACKTEST_MONTHS)
                    bt_per_tf[tf_id] = bt_sum
                    if bt_tr:
                        bt_trades_per_tf[tf_id] = bt_tr
            except Exception as exc:
                log.warning("%s [%s]: signal/backtest failed: %s", t, tf_id, exc)

        if not got_any:
            if t not in failed:
                failed.append(t)
            continue

        if DO_BACKTEST:
            if bt_per_tf:
                backtest_map[t] = bt_per_tf
            if bt_trades_per_tf:
                bt_trades_all[t] = bt_trades_per_tf
        if not DO_SCAN:
            continue

        # Prefer 1D close/change for ticker header & Universe merge
        for pref in ("1D", "1h", "2h", "4h", "30m", "1W", "1M"):
            if pref in tf_summary:
                latest_close = tf_summary[pref]["c"]
                latest_chg = tf_summary[pref]["p"]
                break

        meta = universe_lookup.get(t, {})
        if meta and latest_close is not None:
            meta["c"] = latest_close

        screener_rows.append({
            "t": t,
            "n": meta.get("n", ""),
            "sec": meta.get("sec", ""),
            "cap": meta.get("cap", ""),
            "sc": meta.get("sc"),
            "g": meta.get("g", False),
            "c": latest_close,
            "p": latest_chg,
            "tf": tf_summary,
        })

    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    payload = {
        "meta": {
            "updated_utc": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
            "updated_ist": now_ist.strftime("%Y-%m-%d %H:%M"),
            "alert_tf": ALERT_TIMEFRAME,
            "total_universe": len(universe_rows),
            "total_scanned": len(screener_rows),
            "failed": sorted(set(failed)),
            "min_buy": MIN_BUY_SCORE,
            "min_sell": MIN_SELL_SCORE,
            "score_cap": SCORE_CAP,
            "default_alloc": DEFAULT_ALLOC,
            "run_mode": RUN_MODE,
            "bt_summary_file": BT_SUMMARY_FILE.name,
            "timeframes": [
                {
                    "id": t["id"],
                    "label": t["label"],
                    "lookbacks": t["lookbacks"],
                    "bt_window": t["bt_window"],
                    "note": t["note"],
                }
                for t in TIMEFRAMES
            ],
            "ind_names": IND_NAMES,
            "ind_labels": IND_LABELS,
            "ind_reasons": IND_REASONS,
            "bt_trades_dir": "" if EMBED_BT_TRADES else BT_TRADES_DIR.name,
            "bt_trades_embedded": EMBED_BT_TRADES,
            "holidays": load_nse_holidays(),
            "alert_rule": ALERT_RULE,
            "cost_pct": COST_PCT,
            "sl_atr_mult": SL_ATR_MULT,
            "sl_use_supertrend": SL_USE_SUPERTREND,
        },
        "screener": screener_rows,
        "backtest": backtest_map,
        "universe": universe_rows,
    }
    if EMBED_BT_TRADES:
        payload["backtest_trades"] = bt_trades_all
    return payload, alert_results, bt_trades_all


def main() -> None:
    t0 = time.time()
    _reset_health()

    # Skip scheduled scans cleanly on NSE market holidays (saves Actions minutes & avoids false alerts)
    if SKIP_HOLIDAY and RUN_MODE == "scan":
        today_ist = datetime.now(timezone.utc).astimezone(IST).strftime("%Y-%m-%d")
        hols = load_nse_holidays()
        if today_ist in hols:
            log.info("NSE market holiday (%s — %s) — skipping scan", today_ist, hols[today_ist])
            return

    universe_rows, universe_lookup = load_universe()
    tickers = read_tickers()
    log.info(
        "RUN_MODE=%s | loaded %d tickers (universe=%d) | alert_tf=%s | batch_size=%d",
        RUN_MODE, len(tickers), len(universe_rows), ALERT_TIMEFRAME, BATCH_SIZE,
    )

    if not tickers:
        log.error("No tickers found — aborting")
        return

    # 3 native intervals (30m / 1h / 1d) cover all 7 timeframes; each is loaded from cache + new bars only
    raw_30m = fetch_interval_cached(tickers, "30m", PERIOD_30M, min_bars=TF_MAP["30m"]["min_bars"])
    raw_1h = fetch_interval_cached(tickers, "1h", PERIOD_1H, min_bars=TF_MAP["1h"]["min_bars"])
    raw_1d = fetch_interval_cached(tickers, "1d", PERIOD_1D, min_bars=TF_MAP["1D"]["min_bars"])

    tf_frames: dict[str, dict[str, pd.DataFrame]] = {
        "30m": raw_30m,
        "1h": raw_1h,
        "2h": {},
        "4h": {},
        "1D": raw_1d,
        "1W": {},
        "1M": {},
    }

    for t, df1h in raw_1h.items():
        try:
            d2 = resample_nse_intraday(df1h, 2)
            if len(d2) >= TF_MAP["2h"]["min_bars"]:
                tf_frames["2h"][t] = d2
            d4 = resample_nse_intraday(df1h, 4)
            if len(d4) >= TF_MAP["4h"]["min_bars"]:
                tf_frames["4h"][t] = d4
        except Exception as exc:
            log.warning("%s: intraday resample failed: %s", t, exc)

    for t, df1d in raw_1d.items():
        try:
            dw = resample_calendar(df1d, "W-FRI")
            if len(dw) >= TF_MAP["1W"]["min_bars"]:
                tf_frames["1W"][t] = dw
            dm = resample_calendar(df1d, "ME")
            if len(dm) >= TF_MAP["1M"]["min_bars"]:
                tf_frames["1M"][t] = dm
        except Exception as exc:
            log.warning("%s: calendar resample failed: %s", t, exc)

    any_data = set().union(*[set(v.keys()) for v in tf_frames.values()])
    failed = [t for t in tickers if t not in any_data]

    payload, alert_results, bt_trades_all = build_payload(tickers, universe_rows, universe_lookup, tf_frames, failed)
    health = finalize_health(tickers, tf_frames, payload["meta"]["failed"], time.time() - t0)
    payload["meta"]["health"] = health
    notify_health_errors(health)

    # ---- backtest outputs (RUN_MODE=backtest | full)
    if DO_BACKTEST:
        kb = write_bt_summary(payload["backtest"], health=health)
        log.info("Wrote %s (%.1f KB, %d tickers)", BT_SUMMARY_FILE, kb, len(payload["backtest"]))
        if not EMBED_BT_TRADES:
            n_files, mb = write_bt_trade_files(bt_trades_all)
            log.info("Wrote %d per-ticker backtest trade files to %s (%.2f MB total)", n_files, BT_TRADES_DIR, mb)

    # ---- backtest-only run: no Telegram signal spam, no dashboard rewrite
    if RUN_MODE == "backtest":
        log.info("Backtest run finished in %.1fs | health=%s (%d issues)", time.time() - t0, health["status"], len(health["issues"]))
        return

    # ---- scan outputs (RUN_MODE=scan | full)
    notify(alert_results, screener_rows=payload["screener"], bt_map=payload["backtest"])

    if RUN_MODE == "scan" and EMBED_BT_TRADES:
        # local file:// use: embed the latest stored backtest results into index.html
        stored = load_bt_summary()
        payload["backtest"] = stored.get("backtest", {})
        payload["backtest_trades"] = load_bt_trade_files()
        payload["meta"]["bt_updated"] = stored.get("updated_ist", "")
    elif RUN_MODE == "full":
        payload["meta"]["bt_updated"] = payload["meta"]["updated_ist"]
    # (scan mode without embedding: the dashboard fetches bt_summary.json itself)

    metals = fetch_metals_data()
    if metals:
        payload["metals"] = metals

    OUTPUT_HTML.write_text(build_html(payload), encoding="utf-8")
    elapsed = time.time() - t0
    size_kb = OUTPUT_HTML.stat().st_size / 1024
    log.info(
        "Wrote %s (%.1f KB) | %d ok, %d failed | %.1fs",
        OUTPUT_HTML, size_kb, len(payload["screener"]), len(payload["meta"]["failed"]), elapsed,
    )


if __name__ == "__main__":
    main()
