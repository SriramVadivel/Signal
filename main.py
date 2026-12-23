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

# --- Strategy inputs (same defaults as the Pine script) ---
MIN_BUY_SCORE = 3
MIN_SELL_SCORE = 2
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
    """Read tickers from tickers.txt (case-safe fallback to Tickers.txt)."""
    path = TICKERS_FILE
    if not path.exists():
        alt = BASE_DIR / "Tickers.txt"
        if alt.exists():
            path = alt
        else:
            log.error("Neither tickers.txt nor Tickers.txt found")
            return []

    tickers: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        clean = line.split("#", 1)[0].strip()
        t = normalize_ticker(clean)
        if t:
            tickers.append(t)
    return list(dict.fromkeys(tickers))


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
    if fresh and delta_start:
        delta = fetch_interval_batched(fresh, interval, period, min_bars=1, start=delta_start)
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
    mode_lbl = "full" if force_full else ("delta" if delta_start else "cold")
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
    new_sigs = window["new_signal"].to_numpy()
    buy_scores = window["buy_score"].to_numpy(dtype=float)
    sell_scores = window["sell_score"].to_numpy(dtype=float)
    rsis = window["RSI"].to_numpy(dtype=float)
    adxs = window["ADX"].to_numpy(dtype=float)
    idxs = window.index

    in_pos = False
    entry_price = 0.0
    entry_bar = 0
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

    for i in range(len(window)):
        ns = new_sigs[i]
        price = closes[i]
        if math.isnan(price) or price <= 0:
            continue
        if not in_pos and ns == "BUY":
            row = window.iloc[i]
            in_pos = True
            entry_price = price
            entry_bar = i
            entry_ts = _fmt_ts(idxs[i], tf_id)
            entry_bs = int(round(buy_scores[i])) if not math.isnan(buy_scores[i]) else 0
            entry_ss = int(round(sell_scores[i])) if not math.isnan(sell_scores[i]) else 0
            entry_inds = _row_ind_indices(row)
            entry_rsi = _round_opt(rsis[i], 1)
            entry_adx = _round_opt(adxs[i], 1)
        elif in_pos and ns == "SELL":
            row = window.iloc[i]
            held = i - entry_bar
            out_bs = int(round(buy_scores[i])) if not math.isnan(buy_scores[i]) else 0
            out_ss = int(round(sell_scores[i])) if not math.isnan(sell_scores[i]) else 0
            rets.append((price - entry_price) / entry_price)
            bars_held.append(held)
            trades.append([
                entry_ts,
                _fmt_ts(idxs[i], tf_id),
                round(entry_price, 2),
                round(price, 2),
                entry_bs,
                entry_ss,
                out_bs,
                out_ss,
                held,
                0,
                entry_inds,
                _row_ind_indices(row),
                entry_rsi,
                _round_opt(rsis[i], 1),
                entry_adx,
                _round_opt(adxs[i], 1),
            ])
            in_pos = False

    open_flag = 0
    if in_pos and not math.isnan(closes[-1]) and entry_price > 0:
        last_i = len(window) - 1
        last_row = window.iloc[last_i]
        held = last_i - entry_bar
        out_bs = int(round(buy_scores[last_i])) if not math.isnan(buy_scores[last_i]) else 0
        out_ss = int(round(sell_scores[last_i])) if not math.isnan(sell_scores[last_i]) else 0
        rets.append((closes[last_i] - entry_price) / entry_price)
        bars_held.append(held)
        open_flag = 1
        trades.append([
            entry_ts,
            _fmt_ts(idxs[last_i], tf_id),
            round(entry_price, 2),
            round(float(closes[last_i]), 2),
            entry_bs,
            entry_ss,
            out_bs,
            out_ss,
            held,
            1,
            entry_inds,
            _row_ind_indices(last_row),
            entry_rsi,
            _round_opt(rsis[last_i], 1),
            entry_adx,
            _round_opt(adxs[last_i], 1),
        ])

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


def notify(results: list[dict[str, Any]]) -> None:
    if not results:
        return
    state = load_state()
    blocks: list[str] = []
    sent_keys: dict[str, str] = {}
    for r in results:
        sig = r["new_signal"]
        if not sig:
            continue
        key = f"{r['ticker']}|{ALERT_TIMEFRAME}|{sig}"
        if state.get(key) == r["bar_ts"]:
            continue
        icon = "🟢" if sig == "BUY" else "🔴"
        detail = ", ".join(f"{i['name']}: {i['label']}" for i in r["inds"])
        blocks.append(
            f"{icon} <b>{html.escape(r['ticker'])}</b> [{ALERT_TIMEFRAME}] {sig} @ {r['close']:.2f}\n"
            f"Score BUY {r['buy_score']:.0f} | SELL {r['sell_score']:.0f} ({html.escape(r['bar_ts'])})\n"
            f"<i>{html.escape(detail)}</i>"
        )
        sent_keys[key] = r["bar_ts"]
    if not blocks:
        log.info("No new %s BUY/SELL signals for Telegram", ALERT_TIMEFRAME)
        return
    if send_telegram(f"📈 <b>Signal alerts ({ALERT_TIMEFRAME})</b>\n\n" + "\n\n".join(blocks)):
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
# 6. Build Payload & Generate 4-Page Static HTML Dashboard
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
    background: var(--bg);
    color: var(--text);
    font-family: system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
    font-size: 13px;
    line-height: 1.45;
  }
  .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
  a { color: var(--accent); text-decoration: none; }

  /* Header & Tabs */
  header.topbar {
    position: sticky; top: 0; z-index: 40;
    background: rgba(8, 12, 20, 0.92);
    backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border);
    padding: 10px 18px;
  }
  .topbar-inner {
    max-width: 1680px; margin: 0 auto;
    display: flex; align-items: center; justify-content: space-between;
    gap: 14px; flex-wrap: wrap;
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
  nav.tabs { display: flex; gap: 6px; flex-wrap: wrap; }
  nav.tabs button {
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text-dim);
    padding: 7px 14px;
    border-radius: 8px;
    font-size: 12.5px; font-weight: 600;
    cursor: pointer;
    display: inline-flex; align-items: center; gap: 7px;
    transition: all .15s ease;
  }
  nav.tabs button:hover { color: var(--text); border-color: var(--border-bright); }
  nav.tabs button.active {
    background: var(--accent-bg);
    color: var(--accent);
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
  .dot-live {
    width: 7px; height: 7px; border-radius: 50%; background: var(--buy);
    box-shadow: 0 0 8px var(--buy);
  }

  /* Layout */
  main.container { max-width: 1680px; margin: 0 auto; padding: 16px 18px 40px; }
  .page { display: none; }
  .page.active { display: block; }

  /* Banners & Cards */
  .notice {
    background: var(--warn-bg);
    border: 1px solid rgba(245, 158, 11, 0.35);
    color: #fcd34d;
    padding: 8px 12px; border-radius: 8px;
    font-size: 12px; margin-bottom: 12px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 10px; margin-bottom: 14px;
  }
  .kpi {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 12px 14px;
  }
  .kpi-label { font-size: 11px; color: var(--text-dim); text-transform: uppercase; letter-spacing: .5px; }
  .kpi-val { font-size: 20px; font-weight: 700; margin-top: 4px; font-family: var(--font-mono); }
  .kpi-sub { font-size: 11px; color: var(--text-muted); margin-top: 2px; }

  /* Controls toolbar */
  .toolbar {
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
    background: var(--surface); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 10px 12px; margin-bottom: 12px;
  }
  .toolbar input, .toolbar select, .toolbar button,
  .inline-input, .btn {
    background: var(--bg); color: var(--text);
    border: 1px solid var(--border);
    border-radius: 7px; padding: 6px 10px;
    font-size: 12px; outline: none;
  }
  .toolbar input:focus, .toolbar select:focus, .inline-input:focus {
    border-color: var(--accent);
  }
  .toolbar input[type="search"], .toolbar input.search { min-width: 190px; }
  .toolbar label.ctrl {
    display: inline-flex; align-items: center; gap: 5px;
    font-size: 11.5px; color: var(--text-dim);
  }
  .btn {
    cursor: pointer; font-weight: 600;
    transition: all .15s ease;
    display: inline-flex; align-items: center; gap: 5px;
    background: var(--surface-2);
  }
  .btn:hover { border-color: var(--border-bright); background: var(--surface-3); }
  .btn-primary { background: var(--accent-bg); border-color: rgba(56,189,248,.45); color: var(--accent); }
  .btn-buy { background: var(--buy-bg); border-color: var(--buy-bd); color: var(--buy); }
  .btn-sell { background: var(--sell-bg); border-color: var(--sell-bd); color: var(--sell); }
  .btn-sm { padding: 3px 8px; font-size: 11px; border-radius: 6px; }
  .spacer { flex: 1; }

  /* TF comparison cards (Page 2) */
  .tf-strip {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 8px; margin-bottom: 12px;
  }
  .tf-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 9px; padding: 10px 12px; cursor: pointer;
    transition: all .15s ease;
  }
  .tf-card:hover { border-color: var(--border-bright); }
  .tf-card.active { border-color: var(--accent); background: var(--accent-bg); }
  .tf-card-head { display: flex; justify-content: space-between; align-items: center; font-weight: 700; font-size: 12.5px; }
  .tf-card-pnl { font-family: var(--font-mono); font-size: 15px; font-weight: 700; margin: 4px 0 2px; }
  .tf-card-meta { font-size: 11px; color: var(--text-dim); display: flex; justify-content: space-between; }

  /* Tables */
  .table-wrap {
    overflow-x: auto;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
  }
  table {
    width: 100%; border-collapse: collapse;
    font-size: 12px;
  }
  th, td {
    padding: 7px 8px;
    border-bottom: 1px solid rgba(34, 48, 75, 0.7);
    text-align: center;
    white-space: nowrap;
    vertical-align: middle;
  }
  thead th {
    background: var(--surface-2);
    color: var(--text-dim);
    font-weight: 600;
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: .35px;
    position: sticky; top: 0; z-index: 5;
    user-select: none;
  }
  thead th.sortable { cursor: pointer; }
  thead th.sortable:hover { color: var(--text); }
  thead tr.group-head th {
    background: #111b2f;
    font-size: 10.5px;
    padding: 4px 6px;
    border-bottom: 1px solid var(--border);
    color: var(--accent);
  }
  .sub-h { font-size: 10px !important; padding: 4px 5px !important; }
  td.left, th.left { text-align: left; }
  td.right, th.right { text-align: right; }
  tbody tr.data-row:hover { background: rgba(30, 41, 59, 0.55); }
  tbody tr.data-row.has-open { background: rgba(56, 189, 248, 0.04); }
  tbody tr.detail-row td {
    background: #0b1220;
    text-align: left;
    white-space: normal;
    padding: 12px 14px;
    border-bottom: 2px solid var(--border-bright);
  }
  .grp-l { border-left: 1px solid var(--border-bright); }
  .best-tf { display: inline-block; font-size: 10px; font-weight: 800; letter-spacing: .4px; color: var(--accent);
    background: var(--accent-bg); border: 1px solid rgba(56,189,248,.3); border-radius: 5px; padding: 1px 5px; margin-right: 5px; vertical-align: middle; }
  .best-sub { font-size: 9.5px; margin-top: 3px; white-space: nowrap; }
  .sticky-col {
    position: sticky; left: 0; z-index: 2;
    background: var(--surface);
  }
  thead th.sticky-col { z-index: 7; background: var(--surface-2); }
  tbody tr.data-row:hover .sticky-col { background: #17233a; }

  /* Ticker cell */
  .tk-wrap { display: flex; align-items: center; gap: 6px; }
  .exp-btn {
    width: 18px; height: 18px; border-radius: 4px;
    border: 1px solid var(--border); background: var(--bg);
    color: var(--text-dim); font-size: 10px; cursor: pointer;
    display: inline-flex; align-items: center; justify-content: center;
    padding: 0;
  }
  .exp-btn:hover { color: var(--text); border-color: var(--accent); }
  .tk-name { font-weight: 700; font-size: 12.5px; color: var(--text); }
  .tk-sub { font-size: 10.5px; color: var(--text-muted); max-width: 155px; overflow: hidden; text-overflow: ellipsis; }

  /* Badges & Colors */
  .pos { color: var(--buy); }
  .neg { color: var(--sell); }
  .muted { color: var(--text-muted); }
  .dim { color: var(--text-dim); }
  .warn { color: var(--warn); }

  .sig-pill {
    display: inline-block; min-width: 24px;
    padding: 2px 6px; border-radius: 5px;
    font-size: 10.5px; font-weight: 700; letter-spacing: .2px;
    border: 1px solid transparent;
  }
  .sig-B { background: var(--buy-bg); color: var(--buy); border-color: var(--buy-bd); }
  .sig-S { background: var(--sell-bg); color: var(--sell); border-color: var(--sell-bd); }
  .sig-N { background: var(--none-bg); color: var(--text-muted); border-color: rgba(100,116,139,.25); }
  .sig-X { background: transparent; color: #334155; }
  .sig-mini {
    display: inline-block; width: 14px; height: 14px; line-height: 14px;
    border-radius: 3px; font-size: 9px; font-weight: 700;
    margin-left: 2px; text-align: center;
  }
  .sig-new {
    font-size: 9px; font-weight: 800; padding: 1px 4px; border-radius: 3px;
    background: var(--buy); color: #052e16; margin-left: 3px; vertical-align: middle;
  }
  .sig-new.sell { background: var(--sell); color: #fff; }
  .hist-strip { display: inline-flex; align-items: center; gap: 2px; margin-top: 2px; }
  .cap-pill {
    font-size: 9.5px; font-weight: 700; padding: 1px 5px; border-radius: 4px;
    text-transform: uppercase;
  }
  .cap-LARGE { background: rgba(56,189,248,.16); color: #7dd3fc; }
  .cap-MID { background: rgba(168,85,247,.18); color: #d8b4fe; }
  .cap-SMALL { background: rgba(245,158,11,.18); color: #fcd34d; }
  .status-pill {
    font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 99px;
  }
  .status-OPEN { background: var(--accent-bg); color: var(--accent); border: 1px solid rgba(56,189,248,.4); }
  .status-CLOSED { background: rgba(148,163,184,.15); color: var(--text-dim); border: 1px solid var(--border); }

  /* Active Trade Switch */
  .trade-toggle {
    display: inline-flex; align-items: center; gap: 5px; cursor: pointer;
  }
  .switch {
    position: relative; display: inline-block; width: 32px; height: 18px;
  }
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

  /* Expanded inline drawer */
  .trade-panel {
    background: var(--surface);
    border: 1px solid rgba(56, 189, 248, 0.35);
    border-radius: 9px; padding: 12px; margin-bottom: 12px;
  }
  .trade-panel-title {
    font-size: 12px; font-weight: 700; color: var(--accent);
    margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
  }
  .trade-form-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(125px, 1fr));
    gap: 8px; align-items: end;
  }
  .field label {
    display: block; font-size: 10.5px; color: var(--text-dim); margin-bottom: 3px;
  }
  .field input, .field select {
    width: 100%; background: var(--bg); color: var(--text);
    border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px;
    font-size: 12px;
  }
  .ind-grid-table th, .ind-grid-table td {
    font-size: 11px; padding: 5px 7px;
  }

  /* Bars */
  .bar-bg {
    width: 68px; height: 6px; border-radius: 99px;
    background: var(--bg); overflow: hidden; display: inline-block; vertical-align: middle; margin-left: 5px;
  }
  .bar-fill { height: 100%; border-radius: 99px; }

  /* Analytics grids (Page 4) */
  .analytics-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
    gap: 12px; margin-bottom: 14px;
  }
  .panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 12px 14px;
  }
  .panel h3 {
    margin: 0 0 10px; font-size: 13px; color: var(--text);
    display: flex; justify-content: space-between; align-items: center;
  }

  /* Pagination */
  .pager {
    display: flex; align-items: center; justify-content: space-between;
    margin-top: 10px; font-size: 12px; color: var(--text-dim);
    flex-wrap: wrap; gap: 8px;
  }
  .pager-btns { display: flex; gap: 5px; align-items: center; }

  /* Modal */
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(0,0,0,.68);
    display: none; align-items: center; justify-content: center;
    z-index: 100; padding: 16px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    background: var(--surface); border: 1px solid var(--border-bright);
    border-radius: 12px; width: 100%; max-width: 560px; padding: 18px;
    box-shadow: 0 20px 60px rgba(0,0,0,.6);
  }
  .modal.modal-wide {
    max-width: 1520px; max-height: 92vh;
    display: flex; flex-direction: column;
  }
  .modal-wide-body { overflow: auto; flex: 1; margin-top: 8px; }
  .modal h3 { margin: 0 0 12px; font-size: 15px; }
  .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }

  /* Backtest per-trade drilldown */
  .bt-sub-row { cursor: pointer; transition: background .12s; }
  .bt-sub-row:hover { background: rgba(56, 189, 248, 0.08); }
  .bt-sub-row.active-tf { background: rgba(56, 189, 248, 0.14); outline: 1px solid rgba(56, 189, 248, 0.4); }
  .bt-trades-box {
    margin-top: 12px;
    background: #0d1526;
    border: 1px solid rgba(56, 189, 248, 0.35);
    border-radius: 9px;
    padding: 12px;
  }
  .bt-trades-head {
    display: flex; align-items: center; justify-content: space-between;
    flex-wrap: wrap; gap: 8px; margin-bottom: 10px;
  }
  .bt-trades-title { font-size: 12.5px; font-weight: 700; color: var(--accent); }
  .bt-mini-kpis {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(125px, 1fr));
    gap: 6px; margin-bottom: 10px;
  }
  .bt-mini-kpi {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 7px; padding: 6px 9px;
  }
  .bt-mini-kpi .l { font-size: 9.5px; color: var(--text-muted); text-transform: uppercase; letter-spacing: .4px; }
  .bt-mini-kpi .v { font-size: 13px; font-weight: 700; font-family: var(--font-mono); margin-top: 1px; }
  .pill-btn {
    background: var(--bg); color: var(--text-dim);
    border: 1px solid var(--border); border-radius: 99px;
    padding: 3px 10px; font-size: 11px; font-weight: 600; cursor: pointer;
  }
  .pill-btn:hover { color: var(--text); border-color: var(--border-bright); }
  .pill-btn.active { background: var(--accent-bg); color: var(--accent); border-color: rgba(56,189,248,.5); }
  .bt-tr-row { cursor: pointer; }
  .bt-tr-row:hover { background: rgba(56,189,248,.06); }
  .bt-ind-cmp {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 10px;
  }

  /* Health pill & banner */
  .health-pill {
    font-size: 11px; font-weight: 700; cursor: pointer;
    padding: 4px 10px; border-radius: 99px;
    border: 1px solid var(--border);
    background: var(--surface); color: var(--text-dim);
    display: inline-flex; align-items: center; gap: 6px;
    transition: all .15s ease;
  }
  .health-pill:hover { border-color: var(--border-bright); }
  .health-pill.ok { background: var(--buy-bg); color: var(--buy); border-color: var(--buy-bd); }
  .health-pill.warn { background: var(--warn-bg); color: #fcd34d; border-color: rgba(245,158,11,.4); }
  .health-pill.error { background: var(--sell-bg); color: #fda4af; border-color: var(--sell-bd); }
  .health-strip {
    display: none; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    padding: 8px 14px; border-radius: 9px; margin-bottom: 12px; font-size: 12px;
  }
  .health-strip.show { display: flex; }
  .health-strip.warn { background: var(--warn-bg); border: 1px solid rgba(245,158,11,.38); color: #fde68a; }
  .health-strip.error { background: var(--sell-bg); border: 1px solid var(--sell-bd); color: #fecdd3; }
  .health-issue-card {
    background: var(--bg); border: 1px solid var(--border);
    border-left: 3px solid var(--warn); border-radius: 7px;
    padding: 9px 11px; margin-bottom: 8px; font-size: 12px;
  }
  .health-issue-card.error { border-left-color: var(--sell); }
  .health-issue-card.info { border-left-color: var(--accent); }
  .health-issue-fix { color: var(--buy); font-size: 11.5px; margin-top: 4px; }

  /* Insights & Breadth charts */
  .insights-grid {
    display: grid;
    grid-template-columns: minmax(290px, 1.15fr) minmax(300px, 1fr);
    gap: 10px; margin-bottom: 12px;
  }
  @media (max-width: 980px) { .insights-grid { grid-template-columns: 1fr; } }
  .insight-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 11px 13px;
  }
  .insight-title {
    font-size: 11px; font-weight: 700; color: var(--text-dim);
    text-transform: uppercase; letter-spacing: .45px; margin-bottom: 8px;
    display: flex; justify-content: space-between; align-items: center;
  }
  .action-chips { display: flex; flex-wrap: wrap; gap: 7px; }
  .action-chip {
    background: var(--bg); border: 1px solid var(--border); color: var(--text);
    border-radius: 8px; padding: 7px 10px; cursor: pointer;
    display: inline-flex; flex-direction: column; align-items: flex-start; gap: 2px;
    min-width: 112px; transition: all .15s ease; text-align: left;
  }
  .action-chip:hover { border-color: var(--border-bright); background: var(--surface-2); }
  .action-chip.active { border-color: var(--accent); background: var(--accent-bg); }
  .action-chip .c-lbl { font-size: 10.5px; color: var(--text-dim); font-weight: 600; }
  .action-chip .c-val { font-size: 16px; font-weight: 800; font-family: var(--font-mono); line-height: 1.15; }
  .action-chip .c-sub { font-size: 9.5px; color: var(--text-muted); }

  /* Breadth stacked bar */
  .breadth-row {
    display: grid; grid-template-columns: 36px 1fr 78px; align-items: center;
    gap: 8px; margin-bottom: 5px; cursor: pointer; padding: 2px 4px; border-radius: 5px;
  }
  .breadth-row:hover { background: var(--surface-2); }
  .breadth-row.active { background: var(--accent-bg); }
  .breadth-bar {
    height: 10px; border-radius: 99px; overflow: hidden;
    display: flex; background: var(--bg); border: 1px solid rgba(34,48,75,.5);
  }
  .breadth-seg-b { background: var(--buy); }
  .breadth-seg-n { background: #334155; }
  .breadth-seg-s { background: var(--sell); }

  /* SVG chart box */
  .chart-box {
    background: var(--bg); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px 10px; margin-bottom: 10px;
  }
  .chart-box svg { width: 100%; height: auto; display: block; }
  .chart-head {
    display: flex; justify-content: space-between; align-items: center;
    font-size: 10.5px; color: var(--text-dim); margin-bottom: 4px;
  }

  /* Sector horizontal bars */
  .sec-bars { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
  .sec-bar-pill {
    background: var(--surface); border: 1px solid var(--border); border-radius: 7px;
    padding: 5px 9px; font-size: 11px; cursor: pointer;
    display: inline-flex; align-items: center; gap: 7px; transition: all .15s;
  }
  .sec-bar-pill:hover { border-color: var(--border-bright); }
  .sec-bar-pill.active { border-color: var(--accent); background: var(--accent-bg); }
  .jump-link {
    background: none; border: 1px solid var(--border); color: var(--accent);
    border-radius: 5px; padding: 1px 5px; font-size: 10px; font-weight: 600;
    cursor: pointer; margin-left: 3px;
  }
  .jump-link:hover { background: var(--accent-bg); border-color: var(--accent); }
  .stale-dot {
    color: var(--warn); font-size: 11px; margin-left: 3px; cursor: help;
  }

  footer {
    max-width: 1680px; margin: 0 auto; padding: 0 18px 24px;
    font-size: 11px; color: var(--text-muted);
    display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px;
  }
  @media (max-width: 720px) {
    header.topbar { padding: 8px 12px; }
    main.container { padding: 10px 10px 30px; }
    .kpi-val { font-size: 17px; }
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
      <button data-page="trades">Trade Journal <span class="tab-count" id="tab-open-cnt">0</span></button>
    </nav>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <button type="button" class="health-pill ok" id="health-pill" title="Click for scan schedule, cache stats & error diagnostics">● Checking…</button>
      <div class="meta-pill" id="meta-pill"><span class="dot-live"></span><span id="meta-updated">Loading…</span></div>
    </div>
  </div>
</header>

<main class="container">
  <div class="health-strip" id="health-strip"></div>
  <!-- ======================= PAGE 1: LIVE SCREENER ======================= -->
  <section id="page-screener" class="page active">
    <div id="sc-notice"></div>
    <div class="kpi-grid" id="sc-kpis"></div>
    <div class="insights-grid" id="sc-insights"></div>

    <div class="toolbar">
      <input type="search" id="sc-search" class="search" placeholder="Search ticker, name, sector…">
      <label class="ctrl">Sector
        <select id="sc-sector"><option value="">All Sectors</option></select>
      </label>
      <label class="ctrl">Cap
        <select id="sc-cap">
          <option value="">All Caps</option>
          <option value="LARGE">Large</option>
          <option value="MID">Mid</option>
          <option value="SMALL">Small</option>
        </select>
      </label>
      <label class="ctrl">Focus TF
        <select id="sc-tf"></select>
      </label>
      <label class="ctrl">Signal
        <select id="sc-sig">
          <option value="">All Signals</option>
          <option value="B">BUY</option>
          <option value="S">SELL</option>
          <option value="NB">NEW BUY</option>
          <option value="NS">NEW SELL</option>
          <option value="CONF4">Confluence ≥ 4/7 BUY</option>
          <option value="QBUY">Quality BUY (Score≥65, Pass)</option>
          <option value="EXITW">Exit Watch (Open + SELL/N)</option>
          <option value="N">NEUTRAL</option>
          <option value="TR">Active / Logged Trades</option>
        </select>
      </label>
      <label class="ctrl">View
        <select id="sc-view">
          <option value="matrix">Multi-TF + History</option>
          <option value="indicators">8-Indicator Detail</option>
        </select>
      </label>
      <label class="ctrl">Rows
        <select id="sc-size">
          <option value="50">50</option>
          <option value="100">100</option>
          <option value="250">250</option>
          <option value="9999">All</option>
        </select>
      </label>
      <div class="spacer"></div>
      <span class="muted" id="sc-count">0 rows</span>
    </div>

    <div class="table-wrap"><table id="sc-table"></table></div>
    <div class="pager" id="sc-pager"></div>
  </section>

  <!-- ======================= PAGE 2: BACKTEST (6M) ======================= -->
  <section id="page-backtest" class="page">
    <div id="bt-notice"></div>
    <div class="kpi-grid" id="bt-kpis"></div>
    <div class="tf-strip" id="bt-tf-strip"></div>
    <div class="insight-card" id="bt-sector-chart" style="margin-bottom:12px;"></div>

    <div class="toolbar">
      <button type="button" class="pill-btn" id="bt-edge-btn" title="Show only setups with Net P&L > 0, Win Rate >= 50%, PF >= 1.2, Trades >= 5">★ Profitable Edge Only</button>
      <label class="ctrl">Allocation / Signal (₹)
        <input type="number" id="bt-alloc" min="100" step="500" style="width:110px" class="mono">
      </label>
      <input type="search" id="bt-search" class="search" placeholder="Search ticker, name, sector…">
      <label class="ctrl">Sector
        <select id="bt-sector"><option value="">All Sectors</option></select>
      </label>
      <label class="ctrl">Cap
        <select id="bt-cap">
          <option value="">All Caps</option>
          <option value="LARGE">Large</option>
          <option value="MID">Mid</option>
          <option value="SMALL">Small</option>
        </select>
      </label>
      <label class="ctrl">Timeframe
        <select id="bt-tf"></select>
      </label>
      <label class="ctrl">Sort
        <select id="bt-sort">
          <option value="net_desc">Net P&amp;L (High → Low)</option>
          <option value="net_asc">Net P&amp;L (Low → High)</option>
          <option value="wr_desc">Win Rate (High → Low)</option>
          <option value="pf_desc">Profit Factor (High → Low)</option>
          <option value="dd_asc">Max Drawdown (Low → High)</option>
          <option value="trades_desc">Total Trades (High → Low)</option>
          <option value="ticker_asc">Ticker (A → Z)</option>
        </select>
      </label>
      <label class="ctrl">Rows
        <select id="bt-size">
          <option value="50">50</option>
          <option value="100">100</option>
          <option value="250">250</option>
          <option value="9999">All</option>
        </select>
      </label>
      <div class="spacer"></div>
      <span class="muted" id="bt-count">0 rows</span>
    </div>

    <div class="table-wrap"><table id="bt-table"></table></div>
    <div class="pager" id="bt-pager"></div>
  </section>

  <!-- ======================= PAGE 3: UNIVERSE ======================= -->
  <section id="page-universe" class="page">
    <div class="kpi-grid" id="uni-kpis"></div>
    <div class="sec-bars" id="uni-sector-bars"></div>

    <div class="toolbar">
      <input type="search" id="uni-search" class="search" placeholder="Search ticker, company, sector…">
      <label class="ctrl">Sector
        <select id="uni-sector"><option value="">All Sectors</option></select>
      </label>
      <label class="ctrl">Cap
        <select id="uni-cap">
          <option value="">All Caps</option>
          <option value="LARGE">Large</option>
          <option value="MID">Mid</option>
          <option value="SMALL">Small</option>
        </select>
      </label>
      <label class="ctrl">Quality Gate
        <select id="uni-gate">
          <option value="">All Stocks</option>
          <option value="pass">Passing (ROE&gt;10%, D/E&lt;1.5)</option>
          <option value="fail">Below Gate</option>
        </select>
      </label>
      <label class="ctrl">Rows
        <select id="uni-size">
          <option value="50">50</option>
          <option value="100">100</option>
          <option value="250">250</option>
          <option value="9999">All</option>
        </select>
      </label>
      <div class="spacer"></div>
      <span class="muted" id="uni-count">0 rows</span>
    </div>

    <div class="table-wrap"><table id="uni-table"></table></div>
    <div class="pager" id="uni-pager"></div>
  </section>

  <!-- ======================= PAGE 4: TRADE JOURNAL ======================= -->
  <section id="page-trades" class="page">
    <div class="toolbar">
      <button class="btn btn-primary" id="tr-add-btn">+ Log Manual Trade</button>
      <button class="btn" id="tr-export-btn">Export JSON</button>
      <label class="btn" style="cursor:pointer;">
        Import JSON
        <input type="file" id="tr-import-file" accept=".json,application/json" style="display:none;">
      </label>
      <button class="btn btn-sell" id="tr-clear-btn">Clear All</button>
      <div class="spacer"></div>
      <input type="search" id="tr-search" class="search" placeholder="Search ticker…">
      <label class="ctrl">Status
        <select id="tr-status">
          <option value="">All</option>
          <option value="OPEN">Open</option>
          <option value="CLOSED">Closed</option>
        </select>
      </label>
      <label class="ctrl">Timeframe
        <select id="tr-tf"><option value="">All TFs</option></select>
      </label>
    </div>

    <div id="tr-exit-watch"></div>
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
        <div class="field" style="grid-column: span 2;">
          <label class="trade-toggle"><input type="checkbox" id="m-exited"> Exit Signal Executed / Position Closed</label>
        </div>
        <div class="field m-exit-field"><label>Exit Signal</label>
          <select id="m-xsig"><option value="SELL">SELL</option><option value="BUY">BUY</option><option value="TARGET">TARGET</option><option value="SL">STOP LOSS</option><option value="MANUAL">MANUAL</option></select>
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
<div class="modal-backdrop" id="bt-trades-modal">
  <div class="modal modal-wide">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
      <h3 id="bt-modal-title" style="margin:0;">Backtest Trade Log</h3>
      <button type="button" class="btn btn-sm" id="bt-modal-close">✕ Close</button>
    </div>
    <div class="modal-wide-body" id="bt-modal-body"></div>
  </div>
</div>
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
  <span>Data via Yahoo Finance (.NS). Multi-timeframe signals computed on closed bars using the Diagnostics - NEW engine.</span>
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

  const LS_TRADES = "signal_trades_v1";
  const LS_ALLOC = "signal_bt_alloc_v1";
  const LS_PREFS = "signal_ui_prefs_v1";

  // Lookup maps
  const LIVE_MAP = new Map();
  for (const r of (D.screener || [])) LIVE_MAP.set(r.t, r);
  const UNI_MAP = new Map();
  for (const u of (D.universe || [])) UNI_MAP.set(u.t, u);

  // State
  const BT_TRADE_CACHE = new Map();
  const BT_TRADE_LOADING = new Set();
  const BT_TRADE_ERR = new Map();

  const state = {
    page: "screener",
    trades: loadTrades(),
    alloc: loadAlloc(),
    prefs: loadPrefs(),
    expandedSc: new Set(),
    expandedBt: new Set(),
    selectedBtTf: {},     // rowKey ("TICKER|ROW_TF") -> subTf ("30m".."1M")
    btTradeUi: {},        // "TICKER|TF" -> { filter, sort, dir, size, page, expRows: Set }
    btModal: null,        // { ticker, tf } | null
    sc: { page: 1, sort: "sig", dir: "a" },
    bt: { page: 1, tf: "BEST", sort: "net_desc", edgeOnly: false },
    uni: { page: 1, sort: "sc", dir: "d" },
  };

  // ---------------- Storage Helpers ----------------
  function loadTrades() {
    try {
      const raw = JSON.parse(localStorage.getItem(LS_TRADES) || "[]");
      return Array.isArray(raw) ? raw : [];
    } catch { return []; }
  }
  function saveTrades() {
    localStorage.setItem(LS_TRADES, JSON.stringify(state.trades));
    updateTabCounts();
  }
  function loadAlloc() {
    const v = parseFloat(localStorage.getItem(LS_ALLOC) || "");
    return (!isNaN(v) && v > 0) ? v : (META.default_alloc || 10000);
  }
  function saveAlloc(v) {
    state.alloc = v > 0 ? v : 10000;
    localStorage.setItem(LS_ALLOC, String(state.alloc));
  }
  function loadPrefs() {
    try {
      const p = JSON.parse(localStorage.getItem(LS_PREFS) || "{}");
      return { focusTf: p.focusTf || "1D", viewMode: p.viewMode || "matrix" };
    } catch { return { focusTf: "1D", viewMode: "matrix" }; }
  }
  function savePrefs() {
    localStorage.setItem(LS_PREFS, JSON.stringify(state.prefs));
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
  const pct = (v, d = 2, showSign = true) => {
    if (v == null || isNaN(v)) return "—";
    const sign = (showSign && v > 0) ? "+" : "";
    return sign + Number(v).toFixed(d) + "%";
  };
  const pctRaw = (v, d = 1) => (v == null || isNaN(v)) ? "—" : (Number(v) * 100).toFixed(d) + "%";
  const clsPnL = v => (v == null || isNaN(v) || v === 0) ? "dim" : (v > 0 ? "pos" : "neg");
  const todayStr = () => new Date().toISOString().slice(0, 10);
  const sigText = c => c === "B" ? "BUY" : c === "S" ? "SELL" : c === "N" ? "NEUTRAL" : "—";
  const sigClass = c => c === "B" ? "sig-B" : c === "S" ? "sig-S" : c === "N" ? "sig-N" : "sig-X";
  const indStateClass = lbl => !lbl ? "dim" : lbl.startsWith("BUY") ? "pos" : lbl.startsWith("SELL") ? "neg" : "dim";

  function liveClose(ticker) {
    const r = LIVE_MAP.get(ticker);
    if (!r) {
      const u = UNI_MAP.get(ticker);
      return u ? u.c : null;
    }
    if (r.c != null) return r.c;
    for (const id of ["1D","1h","2h","4h","30m","1W","1M"]) {
      if (r.tf && r.tf[id] && r.tf[id].c != null) return r.tf[id].c;
    }
    return null;
  }

  function calcTrade(tr) {
    const entry = Number(tr.entryPrice) || 0;
    const qty = Number(tr.qty) || 0;
    const charges = Number(tr.charges) || 0;
    const sideMult = tr.side === "SELL" ? -1 : 1;
    const invested = entry * qty;
    const isClosed = !!tr.isExited;
    const refPrice = isClosed
      ? (tr.exitPrice != null && tr.exitPrice !== "" ? Number(tr.exitPrice) : entry)
      : (liveClose(tr.ticker) ?? entry);
    const gross = (refPrice - entry) * qty * sideMult;
    const net = gross - charges;
    const netPct = invested > 0 ? (net / invested) * 100 : 0;
    return { entry, qty, charges, invested, isClosed, refPrice, gross, net, netPct };
  }

  function tradesForTicker(ticker) {
    return state.trades.filter(t => t.ticker === ticker);
  }
  function activeTradeForTicker(ticker) {
    const list = tradesForTicker(ticker);
    return list.find(t => !t.isExited) || list[list.length - 1] || null;
  }

  function portfolioStats(list) {
    let realized = 0, unrealized = 0, totalCharges = 0, openCount = 0, closedCount = 0, wins = 0, openInvested = 0;
    let grossWin = 0, grossLoss = 0;
    for (const tr of list) {
      const c = calcTrade(tr);
      totalCharges += c.charges;
      if (c.isClosed) {
        closedCount++;
        realized += c.net;
        if (c.net > 0) { wins++; grossWin += c.net; }
        else if (c.net < 0) { grossLoss += Math.abs(c.net); }
      } else {
        openCount++;
        unrealized += c.net;
        openInvested += c.invested;
      }
    }
    const overall = realized + unrealized;
    const wr = closedCount > 0 ? (wins / closedCount) * 100 : null;
    const pf = grossLoss > 0 ? (grossWin / grossLoss) : (grossWin > 0 ? Infinity : null);
    return { total: list.length, openCount, closedCount, wins, realized, unrealized, overall, wr, pf, totalCharges, openInvested };
  }

  function newTradeObj(ticker, tf, entryPrice) {
    const ep = Number(entryPrice) || liveClose(ticker) || 100;
    const qty = Math.max(1, Math.floor(state.alloc / ep));
    const nowIso = new Date().toISOString();
    return {
      id: "tr_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6),
      ticker,
      tf: tf || state.prefs.focusTf || "1D",
      side: "BUY",
      entrySignal: "BUY",
      entryPrice: Number(ep.toFixed(2)),
      entryDate: todayStr(),
      qty,
      isExited: false,
      exitSignal: "SELL",
      exitPrice: null,
      exitDate: "",
      charges: 0,
      notes: "",
      createdAt: nowIso,
      updatedAt: nowIso,
    };
  }

  function pagerHtml(total, page, size, idPrefix) {
    const pages = Math.max(1, Math.ceil(total / size));
    const p = Math.min(Math.max(1, page), pages);
    const start = total === 0 ? 0 : (p - 1) * size + 1;
    const end = Math.min(total, p * size);
    return `
      <span>Showing <b class="mono">${start}–${end}</b> of <b class="mono">${total}</b></span>
      <div class="pager-btns">
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="1" ${p <= 1 ? "disabled" : ""}>«</button>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${p - 1}" ${p <= 1 ? "disabled" : ""}>‹ Prev</button>
        <span class="mono" style="padding:0 6px;">${p} / ${pages}</span>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${p + 1}" ${p >= pages ? "disabled" : ""}>Next ›</button>
        <button class="btn btn-sm" data-pg="${idPrefix}" data-val="${pages}" ${p >= pages ? "disabled" : ""}>»</button>
      </div>`;
  }

  function updateTabCounts() {
    document.getElementById("tab-uni-cnt").textContent = (D.universe || []).length;
    const openCnt = state.trades.filter(t => !t.isExited).length;
    document.getElementById("tab-open-cnt").textContent = openCnt;
  }

  // ---------------- Populate Init Controls ----------------
  function initSelectors() {
    document.getElementById("meta-updated").textContent = META.updated_ist
      ? `${META.updated_ist} IST · ${(D.screener || []).length} tickers`
      : `${(D.screener || []).length} tickers`;
    if (META.failed && META.failed.length) {
      document.getElementById("footer-failed").textContent = `No data (${META.failed.length}): ${META.failed.slice(0, 12).join(", ")}${META.failed.length > 12 ? "…" : ""}`;
    }

    const sectors = [...new Set([
      ...(D.universe || []).map(u => u.sec),
      ...(D.screener || []).map(r => r.sec),
    ].filter(Boolean))].sort();
    for (const selId of ["sc-sector", "bt-sector", "uni-sector"]) {
      const el = document.getElementById(selId);
      el.innerHTML = `<option value="">All Sectors</option>` + sectors.map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join("");
    }

    const scTf = document.getElementById("sc-tf");
    scTf.innerHTML = TFS.map(t => `<option value="${t.id}">${t.label}</option>`).join("");
    scTf.value = TF_IDS.includes(state.prefs.focusTf) ? state.prefs.focusTf : (TF_IDS.includes("1D") ? "1D" : TF_IDS[0]);
    state.prefs.focusTf = scTf.value;
    document.getElementById("sc-view").value = state.prefs.viewMode;

    const btTf = document.getElementById("bt-tf");
    btTf.innerHTML = `<option value="BEST">Best TF per Stock</option><option value="ALL">All Stock × TF</option>` +
      TFS.map(t => `<option value="${t.id}">${t.label}</option>`).join("");
    btTf.value = state.bt.tf;
    document.getElementById("bt-alloc").value = state.alloc;

    const trTf = document.getElementById("tr-tf");
    trTf.innerHTML = `<option value="">All TFs</option>` + TFS.map(t => `<option value="${t.id}">${t.label}</option>`).join("");
    document.getElementById("m-tf").innerHTML = TFS.map(t => `<option value="${t.id}">${t.label}</option>`).join("");

    const dl = document.getElementById("ticker-datalist");
    const allTk = [...new Set([...(D.screener || []).map(r => r.t), ...(D.universe || []).map(u => u.t)])].sort();
    dl.innerHTML = allTk.map(t => `<option value="${esc(t)}"></option>`).join("");

    updateTabCounts();
  }

  // ---------------- Tab Routing ----------------
  function switchPage(page) {
    if (!["screener","backtest","universe","trades"].includes(page)) page = "screener";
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
    else if (state.page === "trades") renderTrades();
  }

  // ---------------- PAGE 1: SCREENER ----------------
  function renderScreenerNotice() {
    const el = document.getElementById("sc-notice");
    const missingTfs = TFS.filter(tf => !(D.screener || []).some(r => r.tf && r.tf[tf.id]));
    if (META.seeded_from_legacy) {
      el.innerHTML = `<div class="notice"><span><b>Seeded snapshot:</b> Showing latest live 1D data & full 500-stock universe. Push and run the <code>scan_30min.yml</code> workflow (<code>RUN_MODE=scan python main.py</code>) to populate all 7 timeframes, historical lookbacks, and 6-month backtest stats.</span></div>`;
    } else if (missingTfs.length === TFS.length) {
      el.innerHTML = `<div class="notice"><span>No screener data loaded yet. Run <code>python main.py</code> to fetch NSE multi-timeframe data.</span></div>`;
    } else {
      const notes = [];
      if (TFS.some(t => t.id === "30m")) notes.push("30m covers Yahoo Finance's max 60d window");
      if (missingTfs.length) notes.push(`No bars for: ${missingTfs.map(t => t.id).join(", ")}`);
      el.innerHTML = notes.length
        ? `<div class="notice" style="background:var(--accent-bg);border-color:rgba(56,189,248,.3);color:#bae6fd;"><span>${esc(notes.join(" · "))}</span><span class="dim">Click ▸ on any row to expand all 8 indicators &amp; trade controls.</span></div>`
        : "";
    }
  }

  function renderScreenerKpis() {
    const ps = portfolioStats(state.trades);
    const fTf = state.prefs.focusTf;
    let buys = 0, sells = 0, newB = 0, newS = 0;
    for (const r of (D.screener || [])) {
      const t = r.tf && r.tf[fTf];
      if (!t) continue;
      if (t.s === "B") buys++;
      if (t.s === "S") sells++;
      if (t.ns === "B") newB++;
      if (t.ns === "S") newS++;
    }
    const overallPct = ps.openInvested > 0 ? (ps.overall / ps.openInvested) * 100 : null;
    document.getElementById("sc-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Overall Portfolio P&amp;L</div><div class="kpi-val ${clsPnL(ps.overall)}">${inr(ps.overall, true)}</div><div class="kpi-sub">${ps.total} logged · ${overallPct != null ? pct(overallPct) + " vs open cap" : "Realized + Unrealized"}</div></div>
      <div class="kpi"><div class="kpi-label">Realized P&amp;L</div><div class="kpi-val ${clsPnL(ps.realized)}">${inr(ps.realized, true)}</div><div class="kpi-sub">${ps.closedCount} closed · Charges ${inr(ps.totalCharges)}</div></div>
      <div class="kpi"><div class="kpi-label">Unrealized P&amp;L</div><div class="kpi-val ${clsPnL(ps.unrealized)}">${inr(ps.unrealized, true)}</div><div class="kpi-sub">${ps.openCount} open · Cap ${inr(ps.openInvested)}</div></div>
      <div class="kpi"><div class="kpi-label">Win Rate</div><div class="kpi-val">${ps.wr != null ? ps.wr.toFixed(1) + "%" : "—"}</div><div class="kpi-sub">${ps.wins}/${ps.closedCount} closed winners</div></div>
      <div class="kpi"><div class="kpi-label">Open Positions</div><div class="kpi-val">${ps.openCount}</div><div class="kpi-sub">Active toggles persisted locally</div></div>
      <div class="kpi"><div class="kpi-label">Active Signals (${esc(fTf)})</div><div class="kpi-val"><span class="pos">${buys}</span> / <span class="neg">${sells}</span></div><div class="kpi-sub">NEW: <span class="pos">${newB} B</span> · <span class="neg">${newS} S</span></div></div>
    `;
  }

  // ---------------- Health & Diagnostics ----------------
  function parseIstStr(s) {
    if (!s) return null;
    const m = String(s).match(/(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})/);
    if (!m) return null;
    return new Date(`${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:00+05:30`);
  }
  function nowIstParts() {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Kolkata", weekday: "short",
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hour12: false,
    }).formatToParts(new Date());
    const map = {};
    for (const p of parts) map[p.type] = p.value;
    const mins = parseInt(map.hour, 10) * 60 + parseInt(map.minute, 10);
    const isWknd = map.weekday === "Sat" || map.weekday === "Sun";
    const isOpen = !isWknd && mins >= (9 * 60 + 15) && mins <= (15 * 60 + 45);
    return { isWknd, isOpen, mins, label: isWknd ? "WEEKEND" : (isOpen ? "OPEN" : "CLOSED") };
  }
  function fmtAge(dt) {
    if (!dt || isNaN(dt)) return "—";
    const mins = Math.max(0, Math.round((Date.now() - dt.getTime()) / 60000));
    if (mins < 60) return `${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    if (hrs < 48) return `${hrs}h ${mins % 60}m ago`;
    return `${Math.floor(hrs / 24)}d ${hrs % 24}h ago`;
  }
  function nextScanHint() {
    const p = nowIstParts();
    if (p.isWknd) return "Mon 09:47 IST";
    if (p.mins < 9 * 60 + 47) return "Today 09:47 IST";
    if (p.mins <= 15 * 60 + 17) {
      const slot = Math.floor((p.mins - (9 * 60 + 17)) / 30) * 30 + (9 * 60 + 47);
      const next = slot <= p.mins ? slot + 30 : slot;
      if (next > 15 * 60 + 17) return "Today 15:40 IST (close)";
      const hh = String(Math.floor(next / 60)).padStart(2, "0");
      const mm = String(next % 60).padStart(2, "0");
      return `Today ${hh}:${mm} IST`;
    }
    if (p.mins < 15 * 60 + 40) return "Today 15:40 IST (close)";
    if (p.mins < 16 * 60 + 30) return "Today 16:30 IST (backtest)";
    return "Next weekday 09:47 IST";
  }

  function computeHealthReport() {
    const srv = META.health || null;
    const btSrv = META.bt_health || null;
    const issues = [];
    if (srv && Array.isArray(srv.issues)) for (const i of srv.issues) issues.push({ src: "scan", ...i });
    if (btSrv && Array.isArray(btSrv.issues)) for (const i of btSrv.issues) {
      if (!issues.some(x => x.code === i.code)) issues.push({ src: "backtest", ...i });
    }
    // Backwards-compatible fallback when older index.html lacks meta.health
    if (!srv && META.failed && META.failed.length) {
      issues.push({
        src: "scan", severity: "warn", code: "MISSING_TICKERS",
        title: `${META.failed.length} ticker(s) returned no data`,
        detail: "Missing: " + META.failed.slice(0, 12).join(", "),
        fix: "Verify symbol on Yahoo Finance or remove invalid ticker from universe.csv.",
        tickers: META.failed,
      });
    }
    const market = nowIstParts();
    const scanDt = parseIstStr(META.updated_ist);
    if (scanDt && market.isOpen) {
      const ageMin = (Date.now() - scanDt.getTime()) / 60000;
      if (ageMin > 55) {
        issues.unshift({
          src: "schedule", severity: "error", code: "SCAN_OVERDUE",
          title: `Live scan is ${Math.round(ageMin)}m old during NSE market hours`,
          detail: `Expected every 30 min (09:47–15:40 IST). Last scan: ${META.updated_ist} IST.`,
          fix: "Open GitHub Actions → 30-Min Scan to check delayed/failed runs, or trigger it manually.",
          tickers: [],
        });
      }
    }
    const btDt = parseIstStr(META.bt_updated);
    if (BT_SUMMARY_STATE.status === "error") {
      issues.push({
        src: "backtest", severity: "error", code: "BT_SUMMARY_ERR",
        title: "Could not load bt_summary.json",
        detail: BT_SUMMARY_STATE.err || "Fetch failed",
        fix: "Run the Backtest Scan workflow (RUN_MODE=backtest) or view via GitHub Pages / local HTTP server.",
        tickers: [],
      });
    } else if (btDt && ((Date.now() - btDt.getTime()) / 3600000) > 72) {
      issues.push({
        src: "backtest", severity: "warn", code: "BT_STALE",
        title: `Backtest snapshot is ${fmtAge(btDt)}`,
        detail: `Last updated ${META.bt_updated} IST.`,
        fix: "Check Backtest Scan workflow (runs daily 16:30 IST Mon–Fri).",
        tickers: [],
      });
    }
    const errCnt = issues.filter(i => i.severity === "error").length;
    const warnCnt = issues.filter(i => i.severity === "warn").length;
    const status = errCnt > 0 ? "error" : (warnCnt > 0 ? "warn" : "ok");
    return { status, errCnt, warnCnt, issues, market, scanDt, btDt, srv, btSrv };
  }

  function renderHealthHeader() {
    const h = computeHealthReport();
    const pill = document.getElementById("health-pill");
    pill.className = "health-pill " + h.status;
    pill.textContent = h.status === "error"
      ? `✖ ${h.errCnt} Error${h.errCnt === 1 ? "" : "s"}${h.warnCnt ? " · " + h.warnCnt + " Warn" : ""}`
      : (h.status === "warn" ? `▲ ${h.warnCnt} Warning${h.warnCnt === 1 ? "" : "s"}` : "● Data Healthy");

    const strip = document.getElementById("health-strip");
    if (h.status === "ok") {
      strip.className = "health-strip";
      strip.innerHTML = "";
    } else {
      const top = h.issues.find(i => i.severity === "error") || h.issues.find(i => i.severity === "warn");
      strip.className = "health-strip show " + h.status;
      strip.innerHTML = `<span><b>${esc(top.title)}</b> — ${esc(top.fix)}</span><button type="button" class="btn btn-sm" id="health-open-from-strip">View Diagnostics (${h.issues.length})</button>`;
      const b = document.getElementById("health-open-from-strip");
      if (b) b.addEventListener("click", openHealthModal);
    }
  }

  function openHealthModal() {
    const h = computeHealthReport();
    const fetchObj = (h.srv && h.srv.fetch) || {};
    const tfStats = (h.srv && h.srv.tf_stats) || {};
    const fetchRows = Object.keys(fetchObj).map(iv => {
      const f = fetchObj[iv];
      return `<tr>
        <td class="left"><b>${esc(iv)}</b></td>
        <td>${esc(f.mode || "—")}</td>
        <td class="mono">${f.reused ?? "—"}</td>
        <td class="mono pos">+${f.new_bars ?? 0}</td>
        <td class="mono">${f.stale_refetched ?? 0}</td>
        <td class="mono ${(f.chunks_failed || 0) > 0 ? "neg" : "dim"}">${f.chunks_failed ?? 0}/${f.chunks_total ?? 0}</td>
        <td class="mono dim">${f.elapsed_s != null ? f.elapsed_s + "s" : "—"}</td>
        <td class="left muted mono">${esc(f.delta_start || f.full_at || "—")}</td>
      </tr>`;
    }).join("");

    const tfRows = TFS.map(tdef => {
      const st = tfStats[tdef.id];
      let ok = st ? st.ok : 0, exp = st ? st.expected : (META.total_universe || (D.universe || []).length), bar = st ? st.latest_bar : "", staleN = st ? st.stale_count : 0;
      if (!st) {
        const present = (D.screener || []).filter(r => r.tf && r.tf[tdef.id]);
        ok = present.length;
        bar = present.length ? (present[0].tf[tdef.id].ts || "") : "";
      }
      const ratio = exp > 0 ? Math.min(100, (ok / exp) * 100) : 0;
      return `<tr>
        <td class="left"><b>${esc(tdef.label)}</b></td>
        <td class="mono">${ok} / ${exp}<span class="bar-bg"><span class="bar-fill" style="width:${ratio}%;background:${ratio >= 95 ? "var(--buy)" : ratio >= 80 ? "var(--warn)" : "var(--sell)"};"></span></span></td>
        <td class="mono muted">${esc(bar || "—")}</td>
        <td class="mono ${staleN > 0 ? "warn" : "dim"}">${staleN}</td>
      </tr>`;
    }).join("");

    const issuesHtml = h.issues.length
      ? h.issues.map(i => `<div class="health-issue-card ${esc(i.severity)}">
          <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <b>${i.severity === "error" ? "✖ " : i.severity === "warn" ? "▲ " : "ℹ "}${esc(i.title)}</b>
            <span class="muted" style="font-size:10px;text-transform:uppercase;">${esc(i.src)} · ${esc(i.code)}</span>
          </div>
          <div class="dim" style="margin-top:2px;">${esc(i.detail)}</div>
          ${i.tickers && i.tickers.length ? `<div class="muted mono" style="font-size:10.5px;margin-top:3px;">Tickers: ${esc(i.tickers.slice(0, 20).join(", "))}${i.tickers.length > 20 ? "…" : ""}</div>` : ""}
          <div class="health-issue-fix">→ Fix: ${esc(i.fix)}</div>
        </div>`).join("")
      : `<div class="muted" style="padding:10px 0;">All intervals, caches, and tickers look healthy.</div>`;

    document.getElementById("health-modal-body").innerHTML = `
      <div class="kpi-grid" style="margin-bottom:12px;">
        <div class="kpi"><div class="kpi-label">NSE Market</div><div class="kpi-val ${h.market.isOpen ? "pos" : "dim"}" style="font-size:16px;">${h.market.label}</div><div class="kpi-sub">Mon–Fri 09:15–15:30 IST</div></div>
        <div class="kpi"><div class="kpi-label">Last Scan</div><div class="kpi-val" style="font-size:15px;">${esc(META.updated_ist || "—")}</div><div class="kpi-sub">${fmtAge(h.scanDt)} · ${h.srv ? h.srv.elapsed_s + "s run" : "IST"}</div></div>
        <div class="kpi"><div class="kpi-label">Next Expected Scan</div><div class="kpi-val" style="font-size:14px;color:var(--accent);">${esc(nextScanHint())}</div><div class="kpi-sub">30-Min Scan (09:47–15:40 IST)</div></div>
        <div class="kpi"><div class="kpi-label">Last Backtest</div><div class="kpi-val" style="font-size:15px;">${esc(META.bt_updated || "—")}</div><div class="kpi-sub">${fmtAge(h.btDt)} · Daily 16:30 IST</div></div>
      </div>
      <div style="font-size:12px;font-weight:700;margin:8px 0 6px;">Issues &amp; Recommended Fixes (${h.issues.length})</div>
      ${issuesHtml}
      ${fetchRows ? `<div style="font-size:12px;font-weight:700;margin:12px 0 6px;">Native Interval Fetch &amp; Cache Telemetry</div>
        <div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">Interval</th><th>Mode</th><th>Reused</th><th>New Bars</th><th>Refetched</th><th>Failed Chunks</th><th>Time</th><th class="left">Delta / Seed</th></tr></thead><tbody>${fetchRows}</tbody></table></div>` : ""}
      <div style="font-size:12px;font-weight:700;margin:12px 0 6px;">Per-Timeframe Coverage</div>
      <div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">TF</th><th>Tickers Loaded</th><th>Cohort Latest Bar</th><th>Lagging</th></tr></thead><tbody>${tfRows}</tbody></table></div>
    `;
    document.getElementById("health-modal").classList.add("open");
  }

  function buildEquitySvg(points, startVal, height = 110) {
    if (!points || points.length < 2) return "";
    const w = 720, h = height, pad = 8;
    const vals = points.map(p => p.eq);
    let minV = Math.min(startVal, ...vals), maxV = Math.max(startVal, ...vals);
    if (maxV === minV) { maxV += 1; minV -= 1; }
    const x = i => pad + (i / (points.length - 1)) * (w - pad * 2);
    const y = v => pad + (1 - (v - minV) / (maxV - minV)) * (h - pad * 2);
    const linePts = points.map((p, i) => `${x(i).toFixed(1)},${y(p.eq).toFixed(1)}`).join(" ");
    const baseY = y(startVal).toFixed(1);
    const lastEq = points[points.length - 1].eq;
    const strokeCol = lastEq >= startVal ? "#10b981" : "#f43f5e";
    const fillCol = lastEq >= startVal ? "rgba(16,185,129,0.16)" : "rgba(244,63,94,0.16)";
    const areaPts = `${x(0).toFixed(1)},${baseY} ${linePts} ${x(points.length - 1).toFixed(1)},${baseY}`;
    const circles = points.length <= 60 ? points.map((p, i) => `<circle cx="${x(i).toFixed(1)}" cy="${y(p.eq).toFixed(1)}" r="2.3" fill="${strokeCol}"><title>${esc(p.label)}: ${inr(p.eq)}</title></circle>`).join("") : "";
    return `<div class="chart-box">
      <div class="chart-head"><span>Equity Curve (start ${inr(startVal)})</span><span class="mono">Low ${inr(minV)} · High ${inr(maxV)} · End <b class="${clsPnL(lastEq - startVal)}">${inr(lastEq)}</b></span></div>
      <svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
        <line x1="${pad}" y1="${baseY}" x2="${w - pad}" y2="${baseY}" stroke="#475569" stroke-dasharray="4 4" stroke-width="1"/>
        <polygon points="${areaPts}" fill="${fillCol}"/>
        <polyline points="${linePts}" fill="none" stroke="${strokeCol}" stroke-width="2"/>
        ${circles}
      </svg>
    </div>`;
  }

  function buyConfluenceCount(r) {
    let n = 0;
    for (const id of TF_IDS) { if (r.tf && r.tf[id] && r.tf[id].s === "B") n++; }
    return n;
  }
  function isExitWatchTicker(r) {
    return state.trades.some(tr => {
      if (tr.ticker !== r.t || tr.isExited) return false;
      const tf = r.tf && r.tf[tr.tf || "1D"];
      if (!tf) return false;
      return tr.side === "SELL" ? tf.s === "B" : (tf.s === "S" || tf.s === "N");
    });
  }
  function renderScreenerInsights() {
    const fTf = state.prefs.focusTf;
    const all = D.screener || [];
    const curSig = document.getElementById("sc-sig").value;
    let newB = 0, newS = 0, conf4 = 0, qBuy = 0, exitW = 0;
    for (const r of all) {
      const t = r.tf && r.tf[fTf];
      if (t && t.ns === "B") newB++;
      if (t && t.ns === "S") newS++;
      if (buyConfluenceCount(r) >= 4) conf4++;
      if (t && t.s === "B" && (r.sc ?? 0) >= 65 && r.g) qBuy++;
      if (isExitWatchTicker(r)) exitW++;
    }
    const chip = (val, lbl, count, cls, sub) => `<button type="button" class="action-chip ${curSig === val ? "active" : ""}" data-sc-chip="${val}">
      <span class="c-lbl">${lbl}</span>
      <span class="c-val ${cls}">${count}</span>
      <span class="c-sub">${sub}</span>
    </button>`;

    const breadthRows = TFS.map(tdef => {
      let b = 0, s = 0, n = 0;
      for (const r of all) {
        const tf = r.tf && r.tf[tdef.id];
        if (!tf) continue;
        if (tf.s === "B") b++; else if (tf.s === "S") s++; else n++;
      }
      const tot = b + s + n || 1;
      const bp = (b / tot) * 100, np = (n / tot) * 100, sp = (s / tot) * 100;
      return `<div class="breadth-row ${fTf === tdef.id ? "active" : ""}" data-sc-breadth="${tdef.id}" title="${tdef.label}: ${b} BUY (${bp.toFixed(0)}%) · ${n} NEUTRAL · ${s} SELL (${sp.toFixed(0)}%) — click to focus">
        <b class="mono" style="font-size:11px;">${tdef.label}</b>
        <div class="breadth-bar"><div class="breadth-seg-b" style="width:${bp}%"></div><div class="breadth-seg-n" style="width:${np}%"></div><div class="breadth-seg-s" style="width:${sp}%"></div></div>
        <span class="mono" style="font-size:10.5px;text-align:right;"><span class="pos">${b}</span>/<span class="neg">${s}</span></span>
      </div>`;
    }).join("");

    document.getElementById("sc-insights").innerHTML = `
      <div class="insight-card">
        <div class="insight-title"><span>Quick Action Filters (${esc(fTf)})</span><span class="muted" style="font-weight:400;text-transform:none;">Click any card to filter</span></div>
        <div class="action-chips">
          ${chip("NB", "Fresh BUY", newB, "pos", "New transition")}
          ${chip("CONF4", "Confluence ≥4/7", conf4, "pos", "Multi-TF aligned")}
          ${chip("QBUY", "Quality BUY", qBuy, "pos", "Fund≥65 & Gate")}
          ${chip("EXITW", "Exit Watch", exitW, exitW ? "warn" : "dim", "Open trade alert")}
          ${chip("NS", "Fresh SELL", newS, "neg", "New breakdown")}
        </div>
      </div>
      <div class="insight-card">
        <div class="insight-title"><span>Market Breadth by Timeframe</span><span class="muted" style="font-weight:400;text-transform:none;"><span class="pos">BUY</span> / <span class="neg">SELL</span> · click to focus</span></div>
        ${breadthRows}
      </div>
    `;
  }

  function renderScreener() {
    renderHealthHeader();
    renderScreenerNotice();
    renderScreenerKpis();
    renderScreenerInsights();

    const q = document.getElementById("sc-search").value.trim().toUpperCase();
    const sec = document.getElementById("sc-sector").value;
    const cap = document.getElementById("sc-cap").value;
    const sigF = document.getElementById("sc-sig").value;
    const fTf = state.prefs.focusTf;
    const view = state.prefs.viewMode;
    const size = parseInt(document.getElementById("sc-size").value, 10) || 50;

    let rows = (D.screener || []).filter(r => {
      if (q && !(r.t.toUpperCase().includes(q) || (r.n || "").toUpperCase().includes(q) || (r.sec || "").toUpperCase().includes(q))) return false;
      if (sec && r.sec !== sec) return false;
      if (cap && r.cap !== cap) return false;
      if (sigF) {
        const tf = r.tf && r.tf[fTf];
        if (sigF === "TR") return tradesForTicker(r.t).length > 0;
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

    // Sort
    const sKey = state.sc.sort;
    const dir = state.sc.dir === "d" ? -1 : 1;
    const sigRank = c => c === "B" ? 0 : c === "S" ? 1 : c === "N" ? 2 : 3;
    rows.sort((a, b) => {
      const ta = (a.tf && a.tf[fTf]) || {};
      const tb = (b.tf && b.tf[fTf]) || {};
      let x, y;
      if (sKey === "t") { x = a.t; y = b.t; }
      else if (sKey === "c") { x = a.c ?? -1; y = b.c ?? -1; }
      else if (sKey === "p") { x = ta.p ?? a.p ?? -999; y = tb.p ?? b.p ?? -999; }
      else if (sKey === "bs") { x = ta.bs ?? -1; y = tb.bs ?? -1; }
      else if (sKey === "ss") { x = ta.ss ?? -1; y = tb.ss ?? -1; }
      else if (sKey === "bc") { x = ta.bc ?? 9999; y = tb.bc ?? 9999; }
      else if (sKey === "best") {
        const ba = bestTfInfo(a), bb = bestTfInfo(b);
        x = ba ? ba.net : -1e9; y = bb ? bb.net : -1e9;
      }
      else if (sKey === "pnl") {
        const pa = portfolioStats(tradesForTicker(a.t)).overall;
        const pb = portfolioStats(tradesForTicker(b.t)).overall;
        x = tradesForTicker(a.t).length ? pa : -1e12;
        y = tradesForTicker(b.t).length ? pb : -1e12;
      } else {
        // default signal priority: NEW first, BUY/SELL/NONE, max score, ticker
        const na = ta.ns ? 0 : 1, nb = tb.ns ? 0 : 1;
        if (na !== nb) return (na - nb) * dir;
        const ra = sigRank(ta.s), rb = sigRank(tb.s);
        if (ra !== rb) return (ra - rb) * dir;
        const ma = Math.max(ta.bs ?? 0, ta.ss ?? 0), mb = Math.max(tb.bs ?? 0, tb.ss ?? 0);
        if (ma !== mb) return (mb - ma) * dir;
        return a.t.localeCompare(b.t);
      }
      if (typeof x === "string") return x.localeCompare(y) * dir;
      return (x - y) * dir;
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
        <th class="grp-l sortable" data-sc-sort="best" title="Timeframe with the best 6M backtest net return + its current signal">Best TF${sortArrow("best")}</th>
        <th class="sortable" data-sc-sort="sig">${esc(fTf)} Signal${sortArrow("sig")}</th>
        <th class="sortable" data-sc-sort="bs">Buy${sortArrow("bs")}</th>
        <th class="sortable" data-sc-sort="ss">Sell${sortArrow("ss")}</th>
        <th class="sortable" data-sc-sort="bc">Bars${sortArrow("bc")}</th>
        <th>History (${esc(fTf)})</th>
        ${indTh}
        <th class="right sortable" data-sc-sort="pnl">Trade P&amp;L${sortArrow("pnl")}</th>
      </tr></thead>`;
      const bodyRows = slice.map(r => buildIndicatorRow(r, fTf)).join("");
      tbl.innerHTML = head + `<tbody>${bodyRows || `<tr><td colspan="19" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    } else {
      // Multi-TF Matrix WITH explicit historical sub-columns for 2h (Now,-2h,-4h,-6h) and 4h (Now,-4h,-8h)
      const gHead = `<tr class="group-head">
        <th colspan="4" class="sticky-col left">Stock &amp; Active Trade</th>
        <th class="grp-l" title="Timeframe with the best 6M backtest net return, with its current signal">Best TF</th>
        <th class="grp-l">30m</th>
        <th class="grp-l">1h</th>
        <th colspan="4" class="grp-l">2h History</th>
        <th colspan="3" class="grp-l">4h History</th>
        <th class="grp-l">1D</th>
        <th class="grp-l">1W</th>
        <th class="grp-l">1M</th>
        <th colspan="2" class="grp-l">${esc(fTf)} Focus</th>
        <th class="grp-l">My Trade</th>
      </tr>`;
      const sHead = `<tr>
        <th class="left sticky-col sortable" data-sc-sort="t">Ticker${sortArrow("t")}</th>
        <th>Active</th>
        <th class="right sortable" data-sc-sort="c">Close${sortArrow("c")}</th>
        <th class="right sortable" data-sc-sort="p">Chg%${sortArrow("p")}</th>
        <th class="grp-l sub-h sortable" data-sc-sort="best" title="Best 6M backtest timeframe + its current signal (sort by backtest net %)">TF / Now${sortArrow("best")}</th>
        <th class="grp-l sub-h" title="Current & -30m, -1h, -1.5h (Yahoo 60d max)">Now / Past</th>
        <th class="grp-l sub-h" title="Current & -1h, -2h, -3h">Now / Past</th>
        <th class="grp-l sub-h">Now</th><th class="sub-h">-2h</th><th class="sub-h">-4h</th><th class="sub-h">-6h</th>
        <th class="grp-l sub-h">Now</th><th class="sub-h">-4h</th><th class="sub-h">-8h</th>
        <th class="grp-l sub-h" title="Current & -1D, -2D, -3D">Now / Past</th>
        <th class="grp-l sub-h" title="Current & -1W, -2W">Now / Past</th>
        <th class="grp-l sub-h" title="Current & -1M, -2M">Now / Past</th>
        <th class="grp-l sortable" data-sc-sort="bs">B/S${sortArrow("bs")}</th>
        <th class="sortable" data-sc-sort="bc">Age${sortArrow("bc")}</th>
        <th class="grp-l right sortable" data-sc-sort="pnl">Net P&amp;L${sortArrow("pnl")}</th>
      </tr>`;
      const bodyRows = slice.map(r => buildMatrixRow(r, fTf)).join("");
      tbl.innerHTML = `<thead>${gHead}${sHead}</thead><tbody>${bodyRows || `<tr><td colspan="20" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    }

    document.getElementById("sc-pager").innerHTML = pagerHtml(rows.length, state.sc.page, size, "sc");
  }

  // ---- Best timeframe: TF with the highest 6M backtest net % (same rule as the Backtest page "Best TF"),
  //      shown together with that timeframe's CURRENT signal.
  function bestTfInfo(r) {
    const m = (D.backtest || {})[r.t];
    if (!m) return null;
    const { bestTf, bestNet } = bestTfForTicker(m);
    if (!bestTf) return null;
    const a = m[bestTf];
    return {
      id: bestTf, net: bestNet, n: a[0], w: a[1], dd: a[4],
      wr: a[0] > 0 ? (a[1] / a[0]) * 100 : 0,
      tf: (r.tf && r.tf[bestTf]) || null,
    };
  }

  function bestTfCell(r) {
    const b = bestTfInfo(r);
    if (!b) {
      const tip = Object.keys(D.backtest || {}).length
        ? "No backtest trades for this stock yet"
        : "Backtest results not loaded yet - run the Backtest Scan workflow";
      return `<td class="grp-l muted" title="${esc(tip)}">—</td>`;
    }
    const lbl = (TFS.find(t => t.id === b.id) || {}).label || b.id;
    const t = b.tf;
    const sig = t
      ? `<span class="sig-pill ${sigClass(t.s)}">${esc(t.s)}</span>${t.ns ? `<span class="sig-new ${t.ns === "S" ? "sell" : ""}">N</span>` : ""}`
      : `<span class="muted">—</span>`;
    const tip = `Best timeframe (6M backtest): ${lbl} | Net ${pct(b.net, 1)} | ${b.n} trades | Win ${b.wr.toFixed(0)}% | Max DD ${b.dd}%`
      + (t ? ` | Now: ${sigText(t.s)} (B:${t.bs} S:${t.ss}) @ ${t.ts || ""}` : "");
    return `<td class="grp-l" style="cursor:pointer;" data-jump-bt="${esc(r.t)}|${esc(b.id)}" title="${esc(tip + " — click to open in Backtest")}">
      <div><span class="best-tf">${esc(lbl)}</span>${sig}</div>
      <div class="best-sub ${clsPnL(b.net)}">${pct(b.net, 1)} · ${b.wr.toFixed(0)}% W</div>
    </td>`;
  }

  function compactTfCell(tfObj, tfId) {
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
    return `<td class="grp-l">
      <div title="${esc(title)}"><span class="sig-pill ${sigClass(tfObj.s)}">${esc(tfObj.s)}</span>${newB}</div>
      ${past ? `<div class="hist-strip">${past}</div>` : ""}
    </td>`;
  }

  function histSubCells(tfObj, count, tfId, firstCls) {
    const lbls = (TFS.find(t => t.id === tfId) || {}).lookbacks || [];
    let out = "";
    for (let i = 0; i < count; i++) {
      const cls = i === 0 ? firstCls : "";
      const h = tfObj && tfObj.h && tfObj.h[i];
      if (!h || !h[0]) {
        out += `<td class="${cls} muted">—</td>`;
        continue;
      }
      const tip = `${tfId} ${lbls[i] || ""}: ${sigText(h[0])} (B:${h[1]} S:${h[2]}) @ ${h[3] || ""}`;
      const newBadge = (i === 0 && tfObj.ns) ? `<span class="sig-new ${tfObj.ns === "S" ? "sell" : ""}">N</span>` : "";
      out += `<td class="${cls}" title="${esc(tip)}"><span class="sig-pill ${sigClass(h[0])}">${esc(h[0])}</span>${newBadge}</td>`;
    }
    return out;
  }

  function tickerMetaCell(r, isExp) {
    const capPill = r.cap && r.cap !== "UNCLASSIFIED" ? `<span class="cap-pill cap-${esc(r.cap)}">${esc(r.cap[0])}</span>` : "";
    const d1Bar = r.tf && r.tf["1D"] ? r.tf["1D"].ts : "";
    const cohort1d = (META.health && META.health.tf_stats && META.health.tf_stats["1D"]) ? META.health.tf_stats["1D"].latest_bar : "";
    const staleIcon = (d1Bar && cohort1d && d1Bar < cohort1d) ? `<span class="stale-dot" title="Stale data: latest 1D bar ${esc(d1Bar)} lags cohort ${esc(cohort1d)}">⚠</span>` : "";
    const conf = buyConfluenceCount(r);
    const confPill = conf >= 4 ? `<span class="muted" style="font-size:9.5px;margin-left:3px;" title="${conf}/7 timeframes aligned BUY"><b class="pos">${conf}/7</b></span>` : "";
    return `<td class="left sticky-col">
      <div class="tk-wrap">
        <button class="exp-btn" data-exp-sc="${esc(r.t)}" title="Expand indicators & trade controls">${isExp ? "▾" : "▸"}</button>
        <div>
          <div class="tk-name">${esc(r.t)} ${capPill}${staleIcon}${confPill}</div>
          <div class="tk-sub" title="${esc((r.n || "") + (r.sec ? " · " + r.sec : ""))}">${esc(r.sec || r.n || "")}</div>
        </div>
      </div>
    </td>`;
  }

  function tradeToggleCell(r) {
    const list = tradesForTicker(r.t);
    const active = list.find(t => !t.isExited);
    const checked = !!active;
    const closedOnly = !active && list.length > 0;
    return `<td>
      <label class="trade-toggle" title="${checked ? "Active trade ON (click to toggle off or expand to close)" : (closedOnly ? "Has closed trade — toggle ON for new trade" : "Toggle ON to log active trade")}">
        <span class="switch"><input type="checkbox" data-tr-toggle="${esc(r.t)}" ${checked ? "checked" : ""}><span class="slider"></span></span>
      </label>
      ${closedOnly ? `<div class="muted" style="font-size:9px;">${list.length} closed</div>` : ""}
    </td>`;
  }

  function tradePnlCell(r) {
    const list = tradesForTicker(r.t);
    if (!list.length) return `<td class="grp-l right muted">—</td>`;
    const ps = portfolioStats(list);
    const stPill = ps.openCount > 0 ? `<span class="status-pill status-OPEN">OPEN</span>` : `<span class="status-pill status-CLOSED">CLD</span>`;
    return `<td class="grp-l right">
      <div class="mono ${clsPnL(ps.overall)}" style="font-weight:700;">${inr(ps.overall, true)}</div>
      <div>${stPill}</div>
    </td>`;
  }

  function buildMatrixRow(r, fTf) {
    const isExp = state.expandedSc.has(r.t);
    const list = tradesForTicker(r.t);
    const hasOpen = list.some(t => !t.isExited);
    const ft = (r.tf && r.tf[fTf]) || null;
    const chg = ft && ft.p != null ? ft.p : r.p;
    const bs = ft ? `<span class="pos">${ft.bs}</span>/<span class="neg">${ft.ss}</span>` : "—";
    const age = ft && ft.bc != null ? `${ft.bc}b` : "—";
    let html = `<tr class="data-row ${hasOpen ? "has-open" : ""}">
      ${tickerMetaCell(r, isExp)}
      ${tradeToggleCell(r)}
      <td class="right mono">${num(r.c)}</td>
      <td class="right mono ${clsPnL(chg)}">${pct(chg)}</td>
      ${bestTfCell(r)}
      ${compactTfCell(r.tf && r.tf["30m"], "30m")}
      ${compactTfCell(r.tf && r.tf["1h"], "1h")}
      ${histSubCells(r.tf && r.tf["2h"], 4, "2h", "grp-l")}
      ${histSubCells(r.tf && r.tf["4h"], 3, "4h", "grp-l")}
      ${compactTfCell(r.tf && r.tf["1D"], "1D")}
      ${compactTfCell(r.tf && r.tf["1W"], "1W")}
      ${compactTfCell(r.tf && r.tf["1M"], "1M")}
      <td class="grp-l mono">${bs}</td>
      <td class="mono dim">${age}</td>
      ${tradePnlCell(r)}
    </tr>`;
    if (isExp) html += buildScreenerDetailRow(r, 20);
    return html;
  }

  function buildIndicatorRow(r, fTf) {
    const isExp = state.expandedSc.has(r.t);
    const tf = r.tf && r.tf[fTf];
    const hasOpen = tradesForTicker(r.t).some(t => !t.isExited);
    const chg = tf && tf.p != null ? tf.p : r.p;
    const histBadges = tf && tf.h
      ? tf.h.map((h, i) => `<span class="sig-pill ${sigClass(h[0])}" title="B:${h[1]} S:${h[2]} ${esc(h[3]||"")}">${esc(h[0]||"·")}</span>`).join(" ")
      : "—";
    let indCells = "";
    for (let i = 0; i < 8; i++) {
      if (!tf || !tf.i || tf.i[i] == null) {
        indCells += `<td class="muted">—</td>`;
      } else {
        const sIdx = tf.i[i];
        let lbl = IND_LABELS[sIdx] || "NONE";
        const rsn = IND_REASONS[sIdx] || "";
        if (i === 7 && tf.adx != null) lbl += ` (${tf.adx})`;
        indCells += `<td class="${indStateClass(lbl)}" title="${esc(rsn)}" style="font-weight:600;">${esc(lbl)}</td>`;
      }
    }
    const newB = tf && tf.ns ? `<span class="sig-new ${tf.ns === "S" ? "sell" : ""}">NEW</span>` : "";
    let html = `<tr class="data-row ${hasOpen ? "has-open" : ""}">
      ${tickerMetaCell(r, isExp)}
      ${tradeToggleCell(r)}
      <td class="right mono">${num(r.c)}</td>
      <td class="right mono ${clsPnL(chg)}">${pct(chg)}</td>
      ${bestTfCell(r)}
      <td>${tf ? `<span class="sig-pill ${sigClass(tf.s)}">${esc(sigText(tf.s))}</span>${newB}` : "—"}</td>
      <td class="mono pos">${tf ? tf.bs : "—"}</td>
      <td class="mono neg">${tf ? tf.ss : "—"}</td>
      <td class="mono dim">${tf && tf.bc != null ? tf.bc : "—"}</td>
      <td>${histBadges}</td>
      ${indCells}
      ${tradePnlCell(r)}
    </tr>`;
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
          <span>Active / Latest Trade Control — ${esc(r.t)} <span class="status-pill status-${c.isClosed ? "CLOSED" : "OPEN"}">${c.isClosed ? "CLOSED" : "OPEN"}</span></span>
          <div style="display:flex;gap:6px;align-items:center;">
            <span class="mono ${clsPnL(c.net)}" style="font-size:13px;">Gross: ${inr(c.gross, true)} · Charges: ${inr(c.charges)} · <b>Net: ${inr(c.net, true)} (${pct(c.netPct)})</b></span>
            <button class="btn btn-sm btn-primary" data-new-trade="${esc(r.t)}">+ Another Trade</button>
            <button class="btn btn-sm btn-sell" data-del-trade="${esc(active.id)}">Delete</button>
          </div>
        </div>
        <div class="trade-form-grid">
          <div class="field"><label>Timeframe Respected</label>
            <select data-tf-id="${esc(active.id)}" data-field="tf">${TF_IDS.map(id => `<option value="${id}" ${active.tf === id ? "selected" : ""}>${id}</option>`).join("")}</select>
          </div>
          <div class="field"><label>Entry Signal</label>
            <select data-tf-id="${esc(active.id)}" data-field="side">
              <option value="BUY" ${active.side === "BUY" ? "selected" : ""}>BUY (Long)</option>
              <option value="SELL" ${active.side === "SELL" ? "selected" : ""}>SELL (Short)</option>
            </select>
          </div>
          <div class="field"><label>Entry Price (₹)</label>
            <input type="number" step="0.01" class="mono" data-tf-id="${esc(active.id)}" data-field="entryPrice" value="${esc(active.entryPrice)}">
          </div>
          <div class="field"><label>Quantity</label>
            <input type="number" step="1" min="1" class="mono" data-tf-id="${esc(active.id)}" data-field="qty" value="${esc(active.qty)}">
          </div>
          <div class="field"><label>Capital (₹) helper</label>
            <input type="number" step="100" class="mono" data-tf-id="${esc(active.id)}" data-field="_cap" value="${Math.round(c.invested)}">
          </div>
          <div class="field"><label>Exit Signal Toggle</label>
            <label class="trade-toggle" style="padding:5px 0;">
              <span class="switch"><input type="checkbox" data-tf-id="${esc(active.id)}" data-field="isExited" ${active.isExited ? "checked" : ""}><span class="slider"></span></span>
              <span class="dim">${active.isExited ? "Exited" : "Open"}</span>
            </label>
          </div>
          ${active.isExited ? `
            <div class="field"><label>Exit Price (₹)</label>
              <input type="number" step="0.01" class="mono" data-tf-id="${esc(active.id)}" data-field="exitPrice" value="${esc(active.exitPrice ?? r.c ?? active.entryPrice)}">
            </div>
            <div class="field"><label>Charges / Fees (₹)</label>
              <input type="number" step="0.01" min="0" class="mono" data-tf-id="${esc(active.id)}" data-field="charges" value="${esc(active.charges ?? 0)}">
            </div>
            <div class="field"><label>Exit Date</label>
              <input type="date" data-tf-id="${esc(active.id)}" data-field="exitDate" value="${esc(active.exitDate || todayStr())}">
            </div>` : `
            <div class="field"><label>Charges so far (₹)</label>
              <input type="number" step="0.01" min="0" class="mono" data-tf-id="${esc(active.id)}" data-field="charges" value="${esc(active.charges ?? 0)}">
            </div>
            <div class="field"><label>Live Mark Price (₹)</label>
              <input type="text" class="mono" readonly value="${num(r.c)}">
            </div>`}
        </div>
        ${trList.length > 1 ? `<div class="muted" style="margin-top:6px;font-size:11px;">${trList.length} total trades logged for ${esc(r.t)}. View all in <b>Trade Journal</b>.</div>` : ""}
      </div>`;
    } else {
      tradeHtml = `<div style="margin-bottom:10px;display:flex;align-items:center;gap:10px;">
        <span class="dim">No active trade logged for <b>${esc(r.t)}</b>.</span>
        <button class="btn btn-sm btn-buy" data-new-trade="${esc(r.t)}">+ Take Trade @ ₹${num(r.c)}</button>
      </div>`;
    }

    const indHead = `<tr><th class="left">TF</th><th>Signal</th><th>B/S</th><th>Age</th>${IND_NAMES.map(n => `<th>${esc(n)}</th>`).join("")}<th>RSI</th><th class="left">Bar</th></tr>`;
    const indRows = TFS.map(tdef => {
      const tf = r.tf && r.tf[tdef.id];
      if (!tf) return `<tr><td class="left"><b>${tdef.label}</b></td><td colspan="13" class="muted">No data</td></tr>`;
      const cells = [];
      for (let i = 0; i < 8; i++) {
        const sIdx = tf.i && tf.i[i];
        let lbl = (sIdx != null ? IND_LABELS[sIdx] : "—") || "NONE";
        const rsn = (sIdx != null ? IND_REASONS[sIdx] : "") || "";
        if (i === 7 && tf.adx != null) lbl += ` (${tf.adx})`;
        cells.push(`<td class="${indStateClass(lbl)}" title="${esc(rsn)}">${esc(lbl)}</td>`);
      }
      return `<tr>
        <td class="left"><b>${tdef.label}</b></td>
        <td><span class="sig-pill ${sigClass(tf.s)}">${esc(sigText(tf.s))}</span>${tf.ns ? `<span class="sig-new ${tf.ns === "S" ? "sell" : ""}">NEW</span>` : ""}</td>
        <td class="mono"><span class="pos">${tf.bs}</span>/<span class="neg">${tf.ss}</span></td>
        <td class="mono dim">${tf.bc != null ? tf.bc : "—"}</td>
        ${cells.join("")}
        <td class="mono">${tf.rsi != null ? tf.rsi : "—"}</td>
        <td class="left muted mono">${esc(tf.ts || "")}</td>
      </tr>`;
    }).join("");

    return `<tr class="detail-row"><td colspan="${colspan}">
      ${tradeHtml}
      <div class="table-wrap"><table class="ind-grid-table"><thead>${indHead}</thead><tbody>${indRows}</tbody></table></div>
    </td></tr>`;
  }

  // ---------------- PAGE 2: BACKTEST (6M) ----------------
  function btRowFromArr(ticker, tfId, arr, bestTf, bestNet) {
    const [n, w, gp, gl, dd, netPct, openFlag, avgBars] = arr;
    const wr = n > 0 ? (w / n) * 100 : 0;
    const pf = gl > 0 ? gp / gl : (gp > 0 ? Infinity : null);
    const alloc = state.alloc;
    const netInr = alloc * (netPct / 100);
    const uni = UNI_MAP.get(ticker) || LIVE_MAP.get(ticker) || {};
    return {
      ticker,
      name: uni.n || "",
      sec: uni.sec || "",
      cap: uni.cap || "",
      tf: tfId,
      n, w, gp, gl, dd, netPct, netInr, wr, pf, openFlag, avgBars,
      bestTf, bestNet,
    };
  }

  function bestTfForTicker(btMap) {
    let bestTf = null, bestNet = -Infinity;
    for (const id of TF_IDS) {
      const a = btMap && btMap[id];
      if (!a || a[0] === 0) continue;
      if (a[5] > bestNet) { bestNet = a[5]; bestTf = id; }
    }
    return { bestTf, bestNet: bestTf ? bestNet : null };
  }

  function renderBacktest() {
    const btObj = D.backtest || {};
    const tickers = Object.keys(btObj);
    const notice = document.getElementById("bt-notice");
    if (!tickers.length) {
      notice.innerHTML = BT_SUMMARY_STATE.status === "loading"
        ? `<div class="notice" style="background:var(--accent-bg);border-color:rgba(56,189,248,.3);color:#bae6fd;"><span>Loading backtest results…</span></div>`
        : `<div class="notice"><span><b>No 6-month backtest data yet.</b> Run the <code>Backtest Scan</code> workflow (<code>backtest_scan.yml</code>, or <code>RUN_MODE=backtest python main.py</code>) to compute backtest metrics across all 7 timeframes.${BT_SUMMARY_STATE.err ? ` <span class="dim">(${esc(BT_SUMMARY_STATE.err)})</span>` : ""}</span></div>`;
      document.getElementById("bt-kpis").innerHTML = "";
      document.getElementById("bt-tf-strip").innerHTML = "";
      document.getElementById("bt-table").innerHTML = "";
      document.getElementById("bt-pager").innerHTML = "";
      document.getElementById("bt-count").textContent = "0 rows";
      return;
    }

    const q = document.getElementById("bt-search").value.trim().toUpperCase();
    const sec = document.getElementById("bt-sector").value;
    const cap = document.getElementById("bt-cap").value;
    const tfFilter = document.getElementById("bt-tf").value;
    const sortBy = document.getElementById("bt-sort").value;
    const size = parseInt(document.getElementById("bt-size").value, 10) || 50;

    notice.innerHTML = tfFilter === "30m"
      ? `<div class="notice" style="background:var(--accent-bg);border-color:rgba(56,189,248,.3);color:#bae6fd;"><span><b>30m window note:</b> Yahoo Finance limits 30-minute bars to the last <b>60 days</b>. All other timeframes cover the full 6-month window.</span></div>`
      : `<div class="notice" style="background:var(--accent-bg);border-color:rgba(56,189,248,.25);color:#bae6fd;"><span>Virtual portfolio uses <b>${inr(state.alloc)}</b> fixed allocation per signal (long-only: enter on NEW BUY, exit on NEW SELL; open positions marked-to-market). 30m reflects last 60d max (Yahoo limit).${META.bt_updated ? ` Last backtest run: <b>${esc(META.bt_updated)} IST</b>.` : ""}</span></div>`;

    // Build timeframe summary cards across sector/cap/search filtered tickers
    const baseTickers = tickers.filter(t => {
      const u = UNI_MAP.get(t) || LIVE_MAP.get(t) || {};
      if (q && !(t.toUpperCase().includes(q) || (u.n || "").toUpperCase().includes(q) || (u.sec || "").toUpperCase().includes(q))) return false;
      if (sec && u.sec !== sec) return false;
      if (cap && u.cap !== cap) return false;
      return true;
    });

    let bestOverallTf = "—", bestOverallPnl = -Infinity;
    const stripHtml = TFS.map(tdef => {
      let totN = 0, totW = 0, totGp = 0, totGl = 0, totNetPct = 0;
      for (const t of baseTickers) {
        const a = btObj[t] && btObj[t][tdef.id];
        if (!a) continue;
        totN += a[0]; totW += a[1]; totGp += a[2]; totGl += a[3]; totNetPct += a[5];
      }
      const totPnl = state.alloc * (totNetPct / 100);
      const wr = totN > 0 ? (totW / totN) * 100 : 0;
      const pf = totGl > 0 ? (totGp / totGl).toFixed(2) : (totGp > 0 ? "∞" : "—");
      if (totN > 0 && totPnl > bestOverallPnl) { bestOverallPnl = totPnl; bestOverallTf = tdef.label; }
      return `<div class="tf-card ${tfFilter === tdef.id ? "active" : ""}" data-bt-card="${tdef.id}">
        <div class="tf-card-head"><span>${tdef.label}</span><span class="muted" style="font-weight:400;font-size:10px;">${esc(tdef.id === "30m" ? "60d" : "6M")}</span></div>
        <div class="tf-card-pnl ${clsPnL(totPnl)}">${inr(totPnl, true)}</div>
        <div class="tf-card-meta"><span>WR ${wr.toFixed(1)}%</span><span>PF ${pf}</span><span>${totN} tr</span></div>
      </div>`;
    }).join("");
    document.getElementById("bt-tf-strip").innerHTML = stripHtml;

    // Rows for table
    let rows = [];
    for (const t of baseTickers) {
      const m = btObj[t] || {};
      const { bestTf, bestNet } = bestTfForTicker(m);
      if (tfFilter === "BEST") {
        if (!bestTf) continue;
        rows.push(btRowFromArr(t, bestTf, m[bestTf], bestTf, bestNet));
      } else if (tfFilter === "ALL") {
        for (const id of TF_IDS) {
          if (m[id] && m[id][0] > 0) rows.push(btRowFromArr(t, id, m[id], bestTf, bestNet));
        }
      } else {
        if (m[tfFilter]) rows.push(btRowFromArr(t, tfFilter, m[tfFilter], bestTf, bestNet));
      }
    }
    if (state.bt.edgeOnly) {
      rows = rows.filter(r => r.n >= 5 && r.netPct > 0 && r.wr >= 50 && (r.pf === Infinity || (r.pf ?? 0) >= 1.2));
    }
    const edgeBtn = document.getElementById("bt-edge-btn");
    if (edgeBtn) edgeBtn.classList.toggle("active", !!state.bt.edgeOnly);

    // Sector edge chart across displayed rows
    const secMap = new Map();
    for (const r of rows) {
      const k = r.sec || "Other";
      if (!secMap.has(k)) secMap.set(k, { sec: k, pnl: 0, n: 0 });
      const s = secMap.get(k); s.pnl += r.netInr; s.n++;
    }
    const secArr = [...secMap.values()].sort((a, b) => b.pnl - a.pnl);
    const secShow = secArr.length > 10 ? [...secArr.slice(0, 5), ...secArr.slice(-5)] : secArr;
    const secMax = Math.max(1, ...secShow.map(s => Math.abs(s.pnl)));
    document.getElementById("bt-sector-chart").innerHTML = secShow.length
      ? `<div class="insight-title"><span>Sector Net P&amp;L (${esc(tfFilter)} · ${secArr.length} sectors)</span><span class="muted" style="font-weight:400;text-transform:none;">Top / Bottom sectors · click to filter</span></div>
         <div class="sec-bars" style="margin:0;">${secShow.map(s => `<button type="button" class="sec-bar-pill ${sec === s.sec ? "active" : ""}" data-bt-sec="${esc(s.sec)}">
           <span>${esc(s.sec)}</span>
           <span class="bar-bg" style="width:44px;margin:0;"><span class="bar-fill" style="width:${Math.round(Math.abs(s.pnl)/secMax*100)}%;background:${s.pnl >= 0 ? "var(--buy)" : "var(--sell)"};"></span></span>
           <b class="mono ${clsPnL(s.pnl)}">${inr(s.pnl, true)}</b>
         </button>`).join("")}</div>`
      : "";

    // Aggregate KPIs across displayed rows
    let aggN = 0, aggW = 0, aggGp = 0, aggGl = 0, aggNetPct = 0, maxDd = 0, sumDd = 0;
    for (const r of rows) {
      aggN += r.n; aggW += r.w; aggGp += r.gp; aggGl += r.gl; aggNetPct += r.netPct;
      if (r.dd > maxDd) maxDd = r.dd;
      sumDd += r.dd;
    }
    const aggWr = aggN > 0 ? (aggW / aggN) * 100 : null;
    const aggPf = aggGl > 0 ? aggGp / aggGl : (aggGp > 0 ? Infinity : null);
    const aggNetInr = state.alloc * (aggNetPct / 100);
    const avgDd = rows.length ? sumDd / rows.length : 0;

    document.getElementById("bt-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Total Trades</div><div class="kpi-val">${aggN.toLocaleString("en-IN")}</div><div class="kpi-sub">${rows.length} stock-TF rows</div></div>
      <div class="kpi"><div class="kpi-label">Overall Win Rate</div><div class="kpi-val">${aggWr != null ? aggWr.toFixed(1) + "%" : "—"}</div><div class="kpi-sub">${aggW} wins / ${aggN} trades</div></div>
      <div class="kpi"><div class="kpi-label">Profit Factor</div><div class="kpi-val ${aggPf != null && aggPf >= 1 ? "pos" : "neg"}">${aggPf === Infinity ? "∞" : (aggPf != null ? aggPf.toFixed(2) : "—")}</div><div class="kpi-sub">Gross profit / Gross loss</div></div>
      <div class="kpi"><div class="kpi-label">Avg / Worst Drawdown</div><div class="kpi-val neg">${avgDd.toFixed(1)}%</div><div class="kpi-sub">Worst row: -${maxDd.toFixed(1)}%</div></div>
      <div class="kpi"><div class="kpi-label">Aggregate Net P&amp;L</div><div class="kpi-val ${clsPnL(aggNetInr)}">${inr(aggNetInr, true)}</div><div class="kpi-sub">${pct(rows.length ? aggNetPct / rows.length : 0)} avg / row</div></div>
      <div class="kpi"><div class="kpi-label">Best Timeframe</div><div class="kpi-val pos">${esc(bestOverallTf)}</div><div class="kpi-sub">${bestOverallPnl > -Infinity ? inr(bestOverallPnl, true) : "—"}</div></div>
    `;

    // Sort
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

    const head = `<thead><tr>
      <th class="left">Ticker</th>
      <th class="left">Sector</th>
      <th>Cap</th>
      <th>TF</th>
      <th>Trades</th>
      <th>Win Rate</th>
      <th>Profit Factor</th>
      <th>Max DD%</th>
      <th class="right">Net P&amp;L (₹)</th>
      <th class="right">Net P&amp;L (%)</th>
      <th>Avg Bars</th>
      <th>Best TF</th>
    </tr></thead>`;
    const body = slice.map(r => {
      const key = r.ticker + "|" + r.tf;
      const isExp = state.expandedBt.has(key);
      const pfStr = r.pf === Infinity ? "∞" : (r.pf != null ? r.pf.toFixed(2) : "—");
      const wrColor = r.wr >= 50 ? "var(--buy)" : "var(--sell)";
      let html = `<tr class="data-row">
        <td class="left"><div class="tk-wrap">
          <button class="exp-btn" data-exp-bt="${esc(key)}" title="Compare all 7 timeframes">${isExp ? "▾" : "▸"}</button>
          <div><div class="tk-name">${esc(r.ticker)}<button type="button" class="jump-link" data-jump-sc="${esc(r.ticker)}" title="Open live multi-TF signal on Page 1">Live ↗</button></div><div class="tk-sub">${esc(r.name)}</div></div>
        </div></td>
        <td class="left dim">${esc(r.sec || "—")}</td>
        <td>${r.cap ? `<span class="cap-pill cap-${esc(r.cap)}">${esc(r.cap)}</span>` : "—"}</td>
        <td><b>${esc(r.tf)}</b></td>
        <td class="mono"><button class="btn btn-sm" data-open-bt-tf="${esc(r.ticker)}|${esc(r.tf)}|${esc(key)}" title="Click to inspect all ${r.n} trades for ${esc(r.ticker)} (${esc(r.tf)})" style="font-family:var(--font-mono);padding:2px 7px;">${r.n}</button>${r.openFlag ? ` <span class="status-pill status-OPEN" title="Includes 1 open position marked-to-market">M2M</span>` : ""}</td>
        <td class="mono">${r.wr.toFixed(1)}%<span class="bar-bg"><span class="bar-fill" style="width:${Math.min(100, r.wr)}%;background:${wrColor};"></span></span></td>
        <td class="mono ${r.pf != null && r.pf >= 1 ? "pos" : "neg"}">${pfStr}</td>
        <td class="mono neg">-${r.dd.toFixed(2)}%</td>
        <td class="right mono ${clsPnL(r.netInr)}" style="font-weight:700;">${inr(r.netInr, true)}</td>
        <td class="right mono ${clsPnL(r.netPct)}">${pct(r.netPct)}</td>
        <td class="mono dim">${r.avgBars != null ? r.avgBars.toFixed(1) : "—"}</td>
        <td>${r.bestTf ? `<span class="sig-pill ${r.bestNet >= 0 ? "sig-B" : "sig-S"}">${esc(r.bestTf)} (${pct(r.bestNet, 1)})</span>` : "—"}</td>
      </tr>`;
      if (isExp) {
        const m = btObj[r.ticker] || {};
        const selTf = state.selectedBtTf[key] || null;
        const subRows = TFS.map(tdef => {
          const a = m[tdef.id];
          if (!a) return `<tr><td class="left"><b>${tdef.label}</b></td><td colspan="8" class="muted">No data</td></tr>`;
          const sr = btRowFromArr(r.ticker, tdef.id, a, r.bestTf, r.bestNet);
          const isActiveTf = selTf === tdef.id;
          return `<tr class="bt-sub-row ${isActiveTf ? "active-tf" : ""}" data-select-bt-tf="${esc(key)}|${esc(tdef.id)}">
            <td class="left"><b>${tdef.label}</b> ${tdef.id === "30m" ? `<span class="muted">(60d)</span>` : ""}</td>
            <td class="mono">${sr.n}${sr.openFlag ? " (M2M)" : ""}</td>
            <td class="mono">${sr.wr.toFixed(1)}%</td>
            <td class="mono">${sr.pf === Infinity ? "∞" : (sr.pf != null ? sr.pf.toFixed(2) : "—")}</td>
            <td class="mono neg">-${sr.dd.toFixed(2)}%</td>
            <td class="right mono ${clsPnL(sr.netInr)}">${inr(sr.netInr, true)}</td>
            <td class="right mono ${clsPnL(sr.netPct)}">${pct(sr.netPct)}</td>
            <td class="mono dim">${sr.avgBars.toFixed(1)}</td>
            <td>${sr.n > 0 ? `<button class="btn btn-sm ${isActiveTf ? "btn-primary" : ""}" data-select-bt-tf="${esc(key)}|${esc(tdef.id)}">${isActiveTf ? "Hide Trades ▴" : `View ${sr.n} trades ▸`}</button>` : `<span class="muted">0 trades</span>`}</td>
          </tr>`;
        }).join("");
        const tradeLogHtml = selTf ? renderBtTradesPanel(r.ticker, selTf, false) : `<div class="muted" style="font-size:11.5px;margin-top:8px;">Click any timeframe row (or <b>View N trades</b>) above to inspect every individual trade — entry/exit timestamps, prices, BUY/SELL scores, indicator snapshot, amount used, units, P&amp;L, and running equity curve.</div>`;
        html += `<tr class="detail-row"><td colspan="12">
          <div style="font-size:11.5px;color:var(--accent);font-weight:700;margin-bottom:6px;">All 7 Timeframes — ${esc(r.ticker)} (Allocation: ${inr(state.alloc)}/signal)</div>
          <div class="table-wrap"><table class="ind-grid-table"><thead><tr><th class="left">TF</th><th>Trades</th><th>Win Rate</th><th>Profit Factor</th><th>Max DD%</th><th class="right">Net P&amp;L (₹)</th><th class="right">Net P&amp;L (%)</th><th>Avg Bars</th><th>Trade Log</th></tr></thead><tbody>${subRows}</tbody></table></div>
          ${tradeLogHtml}
        </td></tr>`;
      }
      return html;
    }).join("");

    document.getElementById("bt-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="12" class="muted" style="padding:24px;">No matching backtest rows.</td></tr>`}</tbody>`;
    document.getElementById("bt-pager").innerHTML = pagerHtml(rows.length, state.bt.page, size, "bt");
    if (state.btModal) {
      document.getElementById("bt-modal-body").innerHTML = renderBtTradesPanel(state.btModal.ticker, state.btModal.tf, true);
    }
  }

  // ---------------- Backtest Per-Trade Drilldown Helpers ----------------
  function getBtTradeUi(ticker, tf) {
    const k = `${ticker}|${tf}`;
    if (!state.btTradeUi[k]) {
      state.btTradeUi[k] = { filter: "ALL", sort: "idx", dir: "a", size: 50, page: 1, expRows: new Set() };
    }
    return state.btTradeUi[k];
  }

  function getCachedBtTrades(ticker) {
    if (D.backtest_trades && D.backtest_trades[ticker]) return D.backtest_trades[ticker];
    if (BT_TRADE_CACHE.has(ticker)) return BT_TRADE_CACHE.get(ticker);
    return null;
  }

  function ensureBtTradesLoaded(ticker) {
    if (getCachedBtTrades(ticker) || BT_TRADE_LOADING.has(ticker)) return;
    BT_TRADE_LOADING.add(ticker);
    BT_TRADE_ERR.delete(ticker);
    const dir = META.bt_trades_dir || "bt_trades";
    const url = `${dir}/${encodeURIComponent(ticker)}.json`;
    fetch(url)
      .then(res => {
        if (!res.ok) throw new Error(`HTTP ${res.status} (${url})`);
        return res.json();
      })
      .then(data => {
        BT_TRADE_CACHE.set(ticker, data || {});
        BT_TRADE_LOADING.delete(ticker);
        if (state.page === "backtest" || state.btModal) renderBacktest();
      })
      .catch(err => {
        BT_TRADE_LOADING.delete(ticker);
        BT_TRADE_ERR.set(ticker, err.message || String(err));
        if (state.page === "backtest" || state.btModal) renderBacktest();
      });
  }

  function fmtHoldDuration(inTs, outTs) {
    if (!inTs || !outTs) return "";
    const parse = s => new Date(String(s).replace(" ", "T") + (String(s).length <= 10 ? "T00:00:00+05:30" : "+05:30"));
    const a = parse(inTs), b = parse(outTs);
    if (isNaN(a) || isNaN(b)) return "";
    const mins = Math.max(0, Math.round((b - a) / 60000));
    if (mins < 60) return `${mins}m`;
    const hrs = Math.floor(mins / 60), remM = mins % 60;
    if (hrs < 24) return remM ? `${hrs}h ${remM}m` : `${hrs}h`;
    const days = Math.floor(hrs / 24), remH = hrs % 24;
    return remH && days < 7 ? `${days}d ${remH}h` : `${days}d`;
  }

  function enrichBtTrades(rawList, alloc) {
    let eq = alloc, peak = alloc;
    return rawList.map((t, i) => {
      const [inTs, outTs, inP, outP, inBs, inSs, outBs, outSs, bars, openFlag, inInds, outInds, inRsi, outRsi, inAdx, outAdx] = t;
      const amtUsed = alloc;
      const units = inP > 0 ? alloc / inP : 0;
      const wholeQty = inP > 0 ? Math.floor(alloc / inP) : 0;
      const exitVal = inP > 0 ? alloc * (outP / inP) : alloc;
      const pnl = exitVal - alloc;
      const pnlPct = inP > 0 ? ((outP / inP) - 1) * 100 : 0;
      eq += pnl;
      if (eq > peak) peak = eq;
      const ddPct = peak > 0 ? Math.min(100, ((peak - eq) / peak) * 100) : 0;
      return {
        idx: i + 1, inTs, outTs, inP, outP, inBs, inSs, outBs, outSs, bars,
        openFlag: !!openFlag, inInds: inInds || [], outInds: outInds || [],
        inRsi, outRsi, inAdx, outAdx,
        amtUsed, units, wholeQty, exitVal, pnl, pnlPct, cumEq: eq, ddPct,
        dur: fmtHoldDuration(inTs, outTs),
      };
    });
  }

  function indSummaryTitle(inds, rsi, adx) {
    if (!inds || !inds.length) return "";
    const parts = IND_NAMES.map((name, i) => {
      const idx = inds[i];
      let lbl = idx != null ? (IND_LABELS[idx] || "NONE") : "NONE";
      if (i === 7 && adx != null) lbl += ` (${adx})`;
      return `${name}: ${lbl}`;
    });
    if (rsi != null) parts.push(`RSI val: ${rsi}`);
    return parts.join("\n");
  }

  function exportBtTradesCsv(ticker, tf) {
    const data = getCachedBtTrades(ticker);
    const raw = (data && data[tf]) || [];
    if (!raw.length) { alert("No trades loaded to export."); return; }
    const enriched = enrichBtTrades(raw, state.alloc);
    const csvEsc = v => {
      const s = String(v ?? "");
      return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    };
    const indColsIn = IND_NAMES.map(n => `Entry_${n}`);
    const indColsOut = IND_NAMES.map(n => `Exit_${n}`);
    const headers = [
      "Trade#", "Status", "Ticker", "Timeframe", "Time_In_IST", "Time_Out_IST",
      "Entry_Signal", "Entry_BuyScore", "Entry_SellScore", "Price_In",
      "Exit_Signal", "Exit_BuyScore", "Exit_SellScore", "Price_Out",
      "Amount_Used_INR", "Units_Virtual", "Whole_Shares_At_Alloc", "Exit_Value_INR",
      "PnL_INR", "PnL_Pct", "Bars_Held", "Duration", "Cum_Equity_INR", "Drawdown_Pct",
      "Entry_RSI", "Exit_RSI", "Entry_ADX", "Exit_ADX", ...indColsIn, ...indColsOut,
    ];
    const lines = [headers.join(",")];
    for (const r of enriched) {
      const inLbls = IND_NAMES.map((_, i) => r.inInds[i] != null ? (IND_LABELS[r.inInds[i]] || "NONE") : "");
      const outLbls = IND_NAMES.map((_, i) => r.outInds[i] != null ? (IND_LABELS[r.outInds[i]] || "NONE") : "");
      lines.push([
        r.idx, r.openFlag ? "OPEN_M2M" : "CLOSED", ticker, tf, r.inTs, r.outTs,
        "BUY", r.inBs, r.inSs, r.inP.toFixed(2),
        r.openFlag ? "M2M_OPEN" : "SELL", r.outBs, r.outSs, r.outP.toFixed(2),
        r.amtUsed.toFixed(2), r.units.toFixed(4), r.wholeQty, r.exitVal.toFixed(2),
        r.pnl.toFixed(2), r.pnlPct.toFixed(2), r.bars, r.dur, r.cumEq.toFixed(2), r.ddPct.toFixed(2),
        r.inRsi ?? "", r.outRsi ?? "", r.inAdx ?? "", r.outAdx ?? "", ...inLbls, ...outLbls,
      ].map(csvEsc).join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${ticker}_${tf}_backtest_trades.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 500);
  }

  function renderBtTradesPanel(ticker, tf, inModal) {
    const key = `${ticker}|${tf}`;
    const cached = getCachedBtTrades(ticker);
    if (!cached) {
      ensureBtTradesLoaded(ticker);
      const err = BT_TRADE_ERR.get(ticker);
      if (err) {
        return `<div class="bt-trades-box">
          <div class="bt-trades-title" style="color:var(--warn);">Could not load trade log for ${esc(ticker)} (${esc(tf)})</div>
          <div class="muted" style="font-size:12px;margin-top:4px;">${esc(err)}<br>If you haven't run the <code>backtest_scan.yml</code> workflow (<code>RUN_MODE=backtest python main.py</code>) yet, run it so <code>bt_trades/${esc(ticker)}.json</code> is generated. If viewing locally via <code>file://</code>, browsers block <code>fetch()</code> — use GitHub Pages or a local HTTP server (e.g. <code>python -m http.server</code>).</div>
        </div>`;
      }
      return `<div class="bt-trades-box"><div class="muted">Loading individual trades for <b>${esc(ticker)} (${esc(tf)})</b>…</div></div>`;
    }

    const raw = cached[tf] || [];
    const ui = getBtTradeUi(ticker, tf);
    const enriched = enrichBtTrades(raw, state.alloc);
    const tdef = TFS.find(x => x.id === tf) || {};

    if (!enriched.length) {
      return `<div class="bt-trades-box"><div class="muted">No backtest trades recorded for <b>${esc(ticker)} (${esc(tf)})</b> in this window.</div></div>`;
    }

    const wins = enriched.filter(x => x.pnl > 0);
    const losses = enriched.filter(x => x.pnl <= 0);
    const opens = enriched.filter(x => x.openFlag);
    const bestTr = enriched.reduce((a, b) => b.pnl > a.pnl ? b : a, enriched[0]);
    const worstTr = enriched.reduce((a, b) => b.pnl < a.pnl ? b : a, enriched[0]);
    const totPnl = enriched.reduce((s, x) => s + x.pnl, 0);
    const totCap = enriched.reduce((s, x) => s + x.amtUsed, 0);
    const wr = (wins.length / enriched.length) * 100;

    let filtered = enriched.filter(x => {
      if (ui.filter === "WIN") return x.pnl > 0;
      if (ui.filter === "LOSS") return x.pnl <= 0;
      if (ui.filter === "OPEN") return x.openFlag;
      return true;
    });

    const dir = ui.dir === "d" ? -1 : 1;
    filtered.sort((a, b) => {
      const k = ui.sort;
      if (k === "inTs" || k === "outTs") return String(a[k]).localeCompare(String(b[k])) * dir;
      return ((a[k] ?? 0) - (b[k] ?? 0)) * dir;
    });

    const size = ui.size || 50;
    const pages = Math.max(1, Math.ceil(filtered.length / size));
    ui.page = Math.min(Math.max(1, ui.page), pages);
    const slice = filtered.slice((ui.page - 1) * size, ui.page * size);
    const arrow = k => ui.sort === k ? (ui.dir === "a" ? " ▲" : " ▼") : "";
    const ctxAttr = inModal ? "modal" : "inline";

    const head = `<thead><tr>
      <th class="sortable" data-bttr-sort="${esc(key)}|idx">#${arrow("idx")}</th>
      <th>Status</th>
      <th class="left sortable" data-bttr-sort="${esc(key)}|inTs">Time In (IST)${arrow("inTs")}</th>
      <th class="left sortable" data-bttr-sort="${esc(key)}|outTs">Time Out (IST)${arrow("outTs")}</th>
      <th>Call / Score</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|inP">Price In${arrow("inP")}</th>
      <th>Exit / Score</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|outP">Price Out${arrow("outP")}</th>
      <th class="right">Amt Used</th>
      <th class="right" title="Virtual units = Allocation / Price In (exact P&L match). Hover a row for whole-share count.">Units</th>
      <th class="right">Exit Value</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|pnl">P&amp;L (₹)${arrow("pnl")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|pnlPct">P&amp;L (%)${arrow("pnlPct")}</th>
      <th class="sortable" data-bttr-sort="${esc(key)}|bars">Bars / Hold${arrow("bars")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|cumEq">Cum. Eq (₹)${arrow("cumEq")}</th>
      <th class="right sortable" data-bttr-sort="${esc(key)}|ddPct">DD%${arrow("ddPct")}</th>
    </tr></thead>`;

    const body = slice.map(tr => {
      const isExp = ui.expRows.has(tr.idx);
      const inTip = indSummaryTitle(tr.inInds, tr.inRsi, tr.inAdx);
      const outTip = indSummaryTitle(tr.outInds, tr.outRsi, tr.outAdx);
      const unitTip = tr.wholeQty >= 1
        ? `Whole shares at ${inr(tr.amtUsed)}: ${tr.wholeQty} (cost ${inr(tr.wholeQty * tr.inP)})`
        : `Price > ${inr(tr.amtUsed)} allocation (virtual fractional unit used for P&L)`;
      let h = `<tr class="bt-tr-row" data-bttr-exp="${esc(key)}|${tr.idx}">
        <td class="mono dim">${isExp ? "▾" : "▸"} ${tr.idx}</td>
        <td><span class="status-pill status-${tr.openFlag ? "OPEN" : "CLOSED"}">${tr.openFlag ? "M2M" : "CLD"}</span></td>
        <td class="left mono" style="font-size:11px;">${esc(tr.inTs)}</td>
        <td class="left mono" style="font-size:11px;">${tr.openFlag ? `<span class="warn">${esc(tr.outTs)} (Open)</span>` : esc(tr.outTs)}</td>
        <td title="${esc(inTip)}"><span class="sig-pill sig-B">BUY</span> <span class="mono muted" style="font-size:10.5px;">B:${tr.inBs}/S:${tr.inSs}</span></td>
        <td class="right mono">${num(tr.inP)}</td>
        <td title="${esc(outTip)}"><span class="sig-pill ${tr.openFlag ? "sig-N" : "sig-S"}">${tr.openFlag ? "M2M" : "SELL"}</span> <span class="mono muted" style="font-size:10.5px;">B:${tr.outBs}/S:${tr.outSs}</span></td>
        <td class="right mono">${num(tr.outP)}</td>
        <td class="right mono dim">${inr(tr.amtUsed)}</td>
        <td class="right mono dim" title="${esc(unitTip)}">${tr.units >= 1 ? num(tr.units, 2) : tr.units.toFixed(4)}</td>
        <td class="right mono">${inr(tr.exitVal)}</td>
        <td class="right mono ${clsPnL(tr.pnl)}" style="font-weight:700;">${inr(tr.pnl, true)}</td>
        <td class="right mono ${clsPnL(tr.pnlPct)}">${pct(tr.pnlPct)}</td>
        <td class="mono dim">${tr.bars}b${tr.dur ? ` <span style="font-size:10px;">· ${esc(tr.dur)}</span>` : ""}</td>
        <td class="right mono ${clsPnL(tr.cumEq - state.alloc)}">${inr(tr.cumEq)}</td>
        <td class="right mono neg">-${tr.ddPct.toFixed(2)}%</td>
      </tr>`;
      if (isExp) {
        const cmpRows = IND_NAMES.map((name, i) => {
          const iIdx = tr.inInds[i];
          const oIdx = tr.outInds[i];
          let iLbl = iIdx != null ? (IND_LABELS[iIdx] || "NONE") : "—";
          let oLbl = oIdx != null ? (IND_LABELS[oIdx] || "NONE") : "—";
          if (i === 7 && tr.inAdx != null) iLbl += ` (${tr.inAdx})`;
          if (i === 7 && tr.outAdx != null) oLbl += ` (${tr.outAdx})`;
          const iRsn = iIdx != null ? (IND_REASONS[iIdx] || "") : "";
          const oRsn = oIdx != null ? (IND_REASONS[oIdx] || "") : "";
          return `<tr>
            <td class="left"><b>${esc(name)}</b></td>
            <td class="${indStateClass(iLbl)}" title="${esc(iRsn)}" style="font-weight:600;">${esc(iLbl)}</td>
            <td class="${indStateClass(oLbl)}" title="${esc(oRsn)}" style="font-weight:600;">${esc(oLbl)}</td>
          </tr>`;
        }).join("");
        h += `<tr class="detail-row"><td colspan="16" style="padding:10px 14px;background:#080e1a;">
          <div style="font-size:11px;color:var(--accent);font-weight:700;margin-bottom:6px;">Trade #${tr.idx} Indicator Audit — Entry (${esc(tr.inTs)} · RSI ${tr.inRsi ?? "—"} · ADX ${tr.inAdx ?? "—"}) vs Exit (${esc(tr.outTs)} · RSI ${tr.outRsi ?? "—"} · ADX ${tr.outAdx ?? "—"})</div>
          <div class="table-wrap" style="max-width:680px;"><table class="ind-grid-table"><thead><tr><th class="left">Indicator</th><th>At Entry (BUY B:${tr.inBs}/S:${tr.inSs})</th><th>At Exit (${tr.openFlag ? "M2M" : "SELL"} B:${tr.outBs}/S:${tr.outSs})</th></tr></thead><tbody>${cmpRows}</tbody></table></div>
        </td></tr>`;
      }
      return h;
    }).join("");

    const winLabel = tdef.bt_window || (tf === "30m" ? "60d (Yahoo limit)" : "6mo");
    return `<div class="bt-trades-box" data-bttr-ctx="${ctxAttr}">
      <div class="bt-trades-head">
        <div class="bt-trades-title">${esc(ticker)} · ${esc(tf)} — All ${enriched.length} Trades <span class="muted" style="font-weight:400;">(${esc(winLabel)} · click any trade row for 8-indicator audit)</span></div>
        <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center;">
          <button class="pill-btn ${ui.filter === "ALL" ? "active" : ""}" data-bttr-filter="${esc(key)}|ALL">All (${enriched.length})</button>
          <button class="pill-btn ${ui.filter === "WIN" ? "active" : ""}" data-bttr-filter="${esc(key)}|WIN">Winners (${wins.length})</button>
          <button class="pill-btn ${ui.filter === "LOSS" ? "active" : ""}" data-bttr-filter="${esc(key)}|LOSS">Losers (${losses.length})</button>
          ${opens.length ? `<button class="pill-btn ${ui.filter === "OPEN" ? "active" : ""}" data-bttr-filter="${esc(key)}|OPEN">Open (${opens.length})</button>` : ""}
          <select class="inline-input" style="padding:3px 7px;font-size:11px;" data-bttr-size="${esc(key)}">
            <option value="25" ${ui.size === 25 ? "selected" : ""}>25 / pg</option>
            <option value="50" ${ui.size === 50 ? "selected" : ""}>50 / pg</option>
            <option value="9999" ${ui.size >= 9999 ? "selected" : ""}>All ${enriched.length}</option>
          </select>
          ${!inModal ? `<button class="btn btn-sm" data-bttr-modal="${esc(key)}">⛶ Full Screen</button>` : ""}
          <button class="btn btn-sm btn-primary" data-bttr-csv="${esc(key)}">⬇ Export CSV</button>
        </div>
      </div>
      <div class="bt-mini-kpis">
        <div class="bt-mini-kpi"><div class="l">Trades (W / L)</div><div class="v">${enriched.length} <span class="muted" style="font-size:11px;">(${wins.length}/${losses.length})</span></div></div>
        <div class="bt-mini-kpi"><div class="l">Win Rate</div><div class="v ${wr >= 50 ? "pos" : "neg"}">${wr.toFixed(1)}%</div></div>
        <div class="bt-mini-kpi"><div class="l">Best Trade</div><div class="v pos">${inr(bestTr.pnl, true)} <span style="font-size:10.5px;">(${pct(bestTr.pnlPct, 1)})</span></div></div>
        <div class="bt-mini-kpi"><div class="l">Worst Trade</div><div class="v neg">${inr(worstTr.pnl, true)} <span style="font-size:10.5px;">(${pct(worstTr.pnlPct, 1)})</span></div></div>
        <div class="bt-mini-kpi"><div class="l">Capital Rotated</div><div class="v dim">${inr(totCap)}</div></div>
        <div class="bt-mini-kpi"><div class="l">Net P&amp;L</div><div class="v ${clsPnL(totPnl)}">${inr(totPnl, true)} <span style="font-size:10.5px;">(${pct((totPnl / state.alloc) * 100, 1)})</span></div></div>
      </div>
      ${buildEquitySvg([{ eq: state.alloc, label: "Start" }, ...enriched.map(t => ({ eq: t.cumEq, label: `#${t.idx} ${t.outTs}` }))], state.alloc, inModal ? 120 : 96)}
      <div class="table-wrap" style="max-height:${inModal ? "62vh" : "520px"};overflow:auto;"><table class="ind-grid-table">${head}<tbody>${body || `<tr><td colspan="16" class="muted" style="padding:16px;">No trades match filter.</td></tr>`}</tbody></table></div>
      <div class="pager" style="margin-top:8px;">
        <span>Showing <b class="mono">${filtered.length ? (ui.page - 1) * size + 1 : 0}–${Math.min(filtered.length, ui.page * size)}</b> of <b class="mono">${filtered.length}</b></span>
        <div class="pager-btns">
          <button class="btn btn-sm" data-bttr-pg="${esc(key)}|${ui.page - 1}" ${ui.page <= 1 ? "disabled" : ""}>‹ Prev</button>
          <span class="mono" style="padding:0 6px;">${ui.page} / ${pages}</span>
          <button class="btn btn-sm" data-bttr-pg="${esc(key)}|${ui.page + 1}" ${ui.page >= pages ? "disabled" : ""}>Next ›</button>
        </div>
      </div>
    </div>`;
  }

  // ---------------- PAGE 3: UNIVERSE ----------------
  function renderUniverse() {
    const all = D.universe || [];
    const cntL = all.filter(u => u.cap === "LARGE").length;
    const cntM = all.filter(u => u.cap === "MID").length;
    const cntS = all.filter(u => u.cap === "SMALL").length;
    const passCnt = all.filter(u => u.g).length;
    const scored = all.filter(u => u.sc != null);
    const avgSc = scored.length ? scored.reduce((a, b) => a + b.sc, 0) / scored.length : 0;

    document.getElementById("uni-kpis").innerHTML = `
      <div class="kpi"><div class="kpi-label">Universe Size</div><div class="kpi-val">${all.length}</div><div class="kpi-sub">from universe.csv</div></div>
      <div class="kpi"><div class="kpi-label">Large Cap</div><div class="kpi-val" style="color:#7dd3fc;">${cntL}</div><div class="kpi-sub">NIFTY 100</div></div>
      <div class="kpi"><div class="kpi-label">Mid Cap</div><div class="kpi-val" style="color:#d8b4fe;">${cntM}</div><div class="kpi-sub">NIFTY Midcap 150</div></div>
      <div class="kpi"><div class="kpi-label">Small Cap</div><div class="kpi-val warn">${cntS}</div><div class="kpi-sub">NIFTY Smallcap 250</div></div>
      <div class="kpi"><div class="kpi-label">Passing Quality Gate</div><div class="kpi-val pos">${passCnt}</div><div class="kpi-sub">ROE &gt; 10% &amp; D/E &lt; 1.5</div></div>
      <div class="kpi"><div class="kpi-label">Avg Fundamental Score</div><div class="kpi-val">${avgSc.toFixed(1)}</div><div class="kpi-sub">0–100 within cap bucket</div></div>
    `;

    const q = document.getElementById("uni-search").value.trim().toUpperCase();
    const sec = document.getElementById("uni-sector").value;
    const cap = document.getElementById("uni-cap").value;
    const gate = document.getElementById("uni-gate").value;
    const size = parseInt(document.getElementById("uni-size").value, 10) || 50;

    // Sector distribution clickable pills
    const uSecMap = new Map();
    for (const u of all) { uSecMap.set(u.sec, (uSecMap.get(u.sec) || 0) + 1); }
    const uSecs = [...uSecMap.entries()].sort((a, b) => b[1] - a[1]).slice(0, 12);
    const uMax = uSecs.length ? uSecs[0][1] : 1;
    document.getElementById("uni-sector-bars").innerHTML = uSecs.map(([sName, cnt]) =>
      `<button type="button" class="sec-bar-pill ${sec === sName ? "active" : ""}" data-uni-sec="${esc(sName)}">
        <span>${esc(sName)}</span>
        <span class="bar-bg" style="width:36px;margin:0;"><span class="bar-fill" style="width:${Math.round(cnt/uMax*100)}%;background:var(--accent);"></span></span>
        <b class="mono">${cnt}</b>
      </button>`
    ).join("");

    let rows = all.filter(u => {
      if (q && !(u.t.toUpperCase().includes(q) || (u.n || "").toUpperCase().includes(q) || (u.sec || "").toUpperCase().includes(q))) return false;
      if (sec && u.sec !== sec) return false;
      if (cap && u.cap !== cap) return false;
      if (gate === "pass" && !u.g) return false;
      if (gate === "fail" && u.g) return false;
      return true;
    });

    const sk = state.uni.sort, dir = state.uni.dir === "d" ? -1 : 1;
    rows.sort((a, b) => {
      let x = a[sk], y = b[sk];
      if (sk === "c") { x = liveClose(a.t) ?? a.c; y = liveClose(b.t) ?? b.c; }
      if (x == null && y == null) return 0;
      if (x == null) return 1;
      if (y == null) return -1;
      if (typeof x === "string") return x.localeCompare(y) * dir;
      return (x - y) * dir;
    });

    document.getElementById("uni-count").textContent = `${rows.length} stocks`;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    state.uni.page = Math.min(Math.max(1, state.uni.page), pages);
    const slice = rows.slice((state.uni.page - 1) * size, state.uni.page * size);

    const arrow = k => state.uni.sort === k ? (state.uni.dir === "a" ? " ▲" : " ▼") : "";
    const head = `<thead><tr>
      <th class="left sortable" data-uni-sort="t">Ticker${arrow("t")}</th>
      <th class="left sortable" data-uni-sort="n">Company${arrow("n")}</th>
      <th class="right sortable" data-uni-sort="c">Close (₹)${arrow("c")}</th>
      <th class="left sortable" data-uni-sort="sec">Sector${arrow("sec")}</th>
      <th class="sortable" data-uni-sort="cap">Cap${arrow("cap")}</th>
      <th class="right sortable" data-uni-sort="mc">MCap (₹ Cr)${arrow("mc")}</th>
      <th class="sortable" data-uni-sort="sc">Fund. Score${arrow("sc")}</th>
      <th class="left">Selection Basis (ROE · OPM · RevG · EarnG · D/E · P/E)</th>
      <th>Gate</th>
    </tr></thead>`;

    const body = slice.map(u => {
      const cp = liveClose(u.t) ?? u.c;
      const scPct = u.sc != null ? Math.min(100, Math.max(0, u.sc)) : 0;
      const scColor = scPct >= 65 ? "var(--buy)" : scPct >= 40 ? "var(--warn)" : "var(--sell)";
      const basis = [
        `ROE ${u.roe != null ? pctRaw(u.roe, 1) : "N/A"}`,
        `OPM ${u.opm != null ? pctRaw(u.opm, 1) : "N/A"}`,
        `Rev ${u.rg != null ? pctRaw(u.rg, 1) : "N/A"}`,
        `Earn ${u.eg != null ? pctRaw(u.eg, 1) : "N/A"}`,
        `D/E ${u.de != null ? u.de.toFixed(2) : "N/A"}`,
        `P/E ${u.pe != null ? u.pe.toFixed(1) : "N/A"}`,
        `(${u.mu ?? 0}/6 metrics)`,
      ].join(" · ");
      return `<tr class="data-row">
        <td class="left"><b>${esc(u.t)}</b><button type="button" class="jump-link" data-jump-sc="${esc(u.t)}" title="Open in Live Screener">Live</button><button type="button" class="jump-link" data-jump-bt="${esc(u.t)}|BEST" title="Open in Backtest">BT</button></td>
        <td class="left dim" style="max-width:220px;overflow:hidden;text-overflow:ellipsis;" title="${esc(u.n)}">${esc(u.n)}</td>
        <td class="right mono">${num(cp)}</td>
        <td class="left dim">${esc(u.sec)}</td>
        <td><span class="cap-pill cap-${esc(u.cap)}">${esc(u.cap)}</span></td>
        <td class="right mono dim">${u.mc != null ? Math.round(u.mc).toLocaleString("en-IN") : "—"}</td>
        <td class="mono"><b>${u.sc != null ? u.sc.toFixed(1) : "—"}</b><span class="bar-bg"><span class="bar-fill" style="width:${scPct}%;background:${scColor};"></span></span></td>
        <td class="left muted" style="font-size:11px;">${esc(basis)}</td>
        <td>${u.g ? `<span class="sig-pill sig-B">PASS</span>` : `<span class="sig-pill sig-N">NO</span>`}</td>
      </tr>`;
    }).join("");

    document.getElementById("uni-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="9" class="muted" style="padding:24px;">No matching stocks.</td></tr>`}</tbody>`;
    document.getElementById("uni-pager").innerHTML = pagerHtml(rows.length, state.uni.page, size, "uni");
  }

  // ---------------- PAGE 4: TRADE JOURNAL ----------------
  function groupAnalytics(list, keyFn) {
    const map = new Map();
    for (const tr of list) {
      const k = keyFn(tr);
      if (!map.has(k)) map.set(k, { key: k, total: 0, closed: 0, wins: 0, gross: 0, charges: 0, net: 0 });
      const g = map.get(k);
      const c = calcTrade(tr);
      g.total++;
      g.gross += c.gross;
      g.charges += c.charges;
      g.net += c.net;
      if (c.isClosed) { g.closed++; if (c.net > 0) g.wins++; }
    }
    return [...map.values()].map(g => ({ ...g, wr: g.closed > 0 ? (g.wins / g.closed) * 100 : null }));
  }

  function renderBestWorstList(items) {
    if (!items.length) return `<div class="muted" style="font-size:12px;">Log trades on Page 1 (or click "+ Log Manual Trade") to see performance rankings.</div>`;
    const sorted = [...items].sort((a, b) => b.net - a.net);
    const best = sorted.slice(0, 5);
    const worst = sorted.filter(x => x.net < 0).slice(-5).reverse();
    const rowHtml = g => `<div style="display:flex;justify-content:space-between;align-items:center;padding:5px 0;border-bottom:1px solid rgba(34,48,75,.5);font-size:12px;">
      <span><b>${esc(g.key)}</b> <span class="muted">(${g.total} tr${g.wr != null ? " · WR " + g.wr.toFixed(0) + "%" : ""})</span></span>
      <span class="mono ${clsPnL(g.net)}" style="font-weight:700;">${inr(g.net, true)}</span>
    </div>`;
    return `
      <div style="font-size:11px;color:var(--buy);font-weight:700;margin-bottom:3px;text-transform:uppercase;">Top Performers</div>
      ${best.map(rowHtml).join("")}
      <div style="font-size:11px;color:var(--sell);font-weight:700;margin:10px 0 3px;text-transform:uppercase;">Worst Performers</div>
      ${worst.length ? worst.map(rowHtml).join("") : `<div class="muted" style="font-size:11.5px;">No losing entries yet!</div>`}
    `;
  }

  function renderTrades() {
    const q = document.getElementById("tr-search").value.trim().toUpperCase();
    const stF = document.getElementById("tr-status").value;
    const tfF = document.getElementById("tr-tf").value;

    const ps = portfolioStats(state.trades);
    const exitAlerts = state.trades.filter(tr => {
      if (tr.isExited) return false;
      const r = LIVE_MAP.get(tr.ticker);
      const tf = r && r.tf && r.tf[tr.tf || "1D"];
      return tf && (tr.side === "SELL" ? tf.s === "B" : (tf.s === "S" || tf.s === "N"));
    });
    document.getElementById("tr-exit-watch").innerHTML = exitAlerts.length
      ? `<div class="notice"><span><b>Exit Watch (${exitAlerts.length} open trade${exitAlerts.length === 1 ? "" : "s"}):</b> Signal shifted on ${exitAlerts.map(t => `<b>${esc(t.ticker)} (${esc(t.tf)})</b>`).join(", ")} — review live indicators before holding.</span><button type="button" class="btn btn-sm" data-sc-chip-jump="EXITW">Review on Screener ↗</button></div>`
      : "";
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
      <div class="kpi"><div class="kpi-label">Profit Factor</div><div class="kpi-val ${ps.pf != null && ps.pf >= 1 ? "pos" : "neg"}">${ps.pf === Infinity ? "∞" : (ps.pf != null ? ps.pf.toFixed(2) : "—")}</div><div class="kpi-sub">Closed trades</div></div>
    `;

    // Analytics by timeframe
    const byTf = groupAnalytics(state.trades, t => t.tf || "1D").sort((a, b) => b.net - a.net);
    const maxAbs = Math.max(1, ...byTf.map(g => Math.abs(g.net)));
    document.getElementById("tr-by-tf").innerHTML = `<thead><tr><th class="left">TF</th><th>Tr</th><th>WR%</th><th class="right">Charges</th><th class="right">Net P&amp;L</th><th>Visual</th></tr></thead><tbody>` +
      (byTf.length ? byTf.map(g => `<tr>
        <td class="left"><b>${esc(g.key)}</b></td>
        <td class="mono">${g.total}</td>
        <td class="mono">${g.wr != null ? g.wr.toFixed(0) + "%" : "—"}</td>
        <td class="right mono dim">${inr(g.charges)}</td>
        <td class="right mono ${clsPnL(g.net)}" style="font-weight:700;">${inr(g.net, true)}</td>
        <td><span class="bar-bg" style="width:60px;margin:0;"><span class="bar-fill" style="width:${Math.round(Math.abs(g.net)/maxAbs*100)}%;background:${g.net >= 0 ? "var(--buy)" : "var(--sell)"};"></span></span></td>
      </tr>`).join("") : `<tr><td colspan="6" class="muted" style="padding:14px;">No trades logged yet.</td></tr>`) + `</tbody>`;

    document.getElementById("tr-best-worst-stock").innerHTML = renderBestWorstList(groupAnalytics(state.trades, t => t.ticker));
    document.getElementById("tr-best-worst-combo").innerHTML = renderBestWorstList(groupAnalytics(state.trades, t => `${t.ticker} · ${t.tf || "1D"}`));

    // Filtered detailed log
    const filtered = state.trades.filter(t => {
      if (q && !t.ticker.toUpperCase().includes(q)) return false;
      if (stF === "OPEN" && t.isExited) return false;
      if (stF === "CLOSED" && !t.isExited) return false;
      if (tfF && t.tf !== tfF) return false;
      return true;
    }).sort((a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || ""));

    document.getElementById("tr-log-count").textContent = `${filtered.length} trade${filtered.length === 1 ? "" : "s"}`;
    const head = `<thead><tr>
      <th class="left">Ticker</th>
      <th>TF</th>
      <th>Entry Signal</th>
      <th class="right">Entry Price</th>
      <th class="right">Qty</th>
      <th>Exit Signal</th>
      <th class="right">Exit / Live</th>
      <th class="right">Charges</th>
      <th class="right">Gross P&amp;L</th>
      <th class="right">Net P&amp;L</th>
      <th>Status</th>
      <th>Actions</th>
    </tr></thead>`;
    const body = filtered.map(tr => {
      const c = calcTrade(tr);
      return `<tr class="data-row">
        <td class="left"><b>${esc(tr.ticker)}</b>${tr.notes ? `<div class="tk-sub" title="${esc(tr.notes)}">${esc(tr.notes)}</div>` : ""}</td>
        <td><b>${esc(tr.tf || "1D")}</b></td>
        <td><span class="sig-pill ${tr.side === "SELL" ? "sig-S" : "sig-B"}">${esc(tr.entrySignal || tr.side)}</span><div class="muted" style="font-size:10px;">${esc(tr.entryDate || "")}</div></td>
        <td class="right mono">${num(c.entry)}</td>
        <td class="right mono">${c.qty}</td>
        <td>${c.isClosed ? `<span class="sig-pill sig-N">${esc(tr.exitSignal || "EXIT")}</span><div class="muted" style="font-size:10px;">${esc(tr.exitDate || "")}</div>` : `<span class="muted">Mark</span>`}</td>
        <td class="right mono">${num(c.refPrice)}</td>
        <td class="right mono dim">${inr(c.charges)}</td>
        <td class="right mono ${clsPnL(c.gross)}">${inr(c.gross, true)}</td>
        <td class="right mono ${clsPnL(c.net)}" style="font-weight:700;">${inr(c.net, true)}<div style="font-size:10px;font-weight:400;">${pct(c.netPct)}</div></td>
        <td><span class="status-pill status-${c.isClosed ? "CLOSED" : "OPEN"}">${c.isClosed ? "CLOSED" : "OPEN"}</span></td>
        <td>
          <button class="btn btn-sm" data-edit-trade="${esc(tr.id)}">Edit</button>
          <button class="btn btn-sm btn-sell" data-del-trade="${esc(tr.id)}">Del</button>
        </td>
      </tr>`;
    }).join("");
    document.getElementById("tr-log-table").innerHTML = head + `<tbody>${body || `<tr><td colspan="12" class="muted" style="padding:24px;">No trades logged yet. Toggle a trade ON in Page 1 or click <b>+ Log Manual Trade</b>.</td></tr>`}</tbody>`;
  }

  // ---------------- Modal (Manual / Edit Trade) ----------------
  function openTradeModal(tr, defaultTicker = "") {
    const isEdit = !!tr;
    document.getElementById("modal-title").textContent = isEdit ? `Edit Trade — ${tr.ticker}` : "Log Manual Trade";
    document.getElementById("m-id").value = isEdit ? tr.id : "";
    document.getElementById("m-ticker").value = isEdit ? tr.ticker : defaultTicker;
    document.getElementById("m-tf").value = isEdit ? (tr.tf || "1D") : state.prefs.focusTf;
    document.getElementById("m-side").value = isEdit ? (tr.side || "BUY") : "BUY";
    document.getElementById("m-edate").value = isEdit ? (tr.entryDate || todayStr()) : todayStr();
    const defPrice = isEdit ? tr.entryPrice : (defaultTicker ? (liveClose(defaultTicker) || "") : "");
    document.getElementById("m-eprice").value = defPrice;
    document.getElementById("m-qty").value = isEdit ? tr.qty : (defPrice ? Math.max(1, Math.floor(state.alloc / defPrice)) : 10);
    document.getElementById("m-exited").checked = isEdit ? !!tr.isExited : false;
    document.getElementById("m-xsig").value = isEdit ? (tr.exitSignal || "SELL") : "SELL";
    document.getElementById("m-xdate").value = isEdit ? (tr.exitDate || todayStr()) : todayStr();
    document.getElementById("m-xprice").value = isEdit && tr.exitPrice != null ? tr.exitPrice : "";
    document.getElementById("m-charges").value = isEdit ? (tr.charges || 0) : 0;
    document.getElementById("m-notes").value = isEdit ? (tr.notes || "") : "";
    syncModalExitFields();
    document.getElementById("trade-modal").classList.add("open");
  }
  function syncModalExitFields() {
    const show = document.getElementById("m-exited").checked;
    document.querySelectorAll(".m-exit-field").forEach(el => { el.style.opacity = show ? "1" : "0.4"; });
  }
  function closeTradeModal() {
    document.getElementById("trade-modal").classList.remove("open");
  }

  // ---------------- Event Wiring ----------------
  document.querySelectorAll("nav.tabs button").forEach(b => b.addEventListener("click", () => switchPage(b.dataset.page)));

  // Screener filters
  for (const id of ["sc-search","sc-sector","sc-cap","sc-sig","sc-size"]) {
    document.getElementById(id).addEventListener("input", () => { state.sc.page = 1; renderScreener(); });
    document.getElementById(id).addEventListener("change", () => { state.sc.page = 1; renderScreener(); });
  }
  document.getElementById("sc-tf").addEventListener("change", e => {
    state.prefs.focusTf = e.target.value; savePrefs(); state.sc.page = 1; renderScreener();
  });
  document.getElementById("sc-view").addEventListener("change", e => {
    state.prefs.viewMode = e.target.value; savePrefs(); renderScreener();
  });

  // Backtest filters
  document.getElementById("bt-alloc").addEventListener("input", e => {
    const v = parseFloat(e.target.value);
    if (!isNaN(v) && v > 0) { saveAlloc(v); renderBacktest(); }
  });
  for (const id of ["bt-search","bt-sector","bt-cap","bt-sort","bt-size"]) {
    document.getElementById(id).addEventListener("input", () => { state.bt.page = 1; renderBacktest(); });
    document.getElementById(id).addEventListener("change", () => { state.bt.page = 1; renderBacktest(); });
  }
  document.getElementById("bt-tf").addEventListener("change", e => {
    state.bt.tf = e.target.value; state.bt.page = 1; renderBacktest();
  });

  // Universe filters
  for (const id of ["uni-search","uni-sector","uni-cap","uni-gate","uni-size"]) {
    document.getElementById(id).addEventListener("input", () => { state.uni.page = 1; renderUniverse(); });
    document.getElementById(id).addEventListener("change", () => { state.uni.page = 1; renderUniverse(); });
  }

  // Trade Journal filters & actions
  for (const id of ["tr-search","tr-status","tr-tf"]) {
    document.getElementById(id).addEventListener("input", renderTrades);
    document.getElementById(id).addEventListener("change", renderTrades);
  }
  document.getElementById("tr-add-btn").addEventListener("click", () => openTradeModal(null));
  document.getElementById("m-exited").addEventListener("change", syncModalExitFields);
  document.getElementById("m-cancel").addEventListener("click", closeTradeModal);
  document.getElementById("trade-modal").addEventListener("click", e => { if (e.target.id === "trade-modal") closeTradeModal(); });
  document.getElementById("bt-modal-close").addEventListener("click", () => {
    state.btModal = null;
    document.getElementById("bt-trades-modal").classList.remove("open");
  });
  document.getElementById("bt-trades-modal").addEventListener("click", e => {
    if (e.target.id === "bt-trades-modal") {
      state.btModal = null;
      document.getElementById("bt-trades-modal").classList.remove("open");
    }
  });
  document.getElementById("modal-form").addEventListener("submit", e => {
    e.preventDefault();
    const id = document.getElementById("m-id").value;
    let ticker = document.getElementById("m-ticker").value.trim().toUpperCase();
    if (ticker && !ticker.includes(".") && !ticker.startsWith("^")) ticker += ".NS";
    const exited = document.getElementById("m-exited").checked;
    const xpriceRaw = document.getElementById("m-xprice").value;
    const obj = {
      id: id || ("tr_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6)),
      ticker,
      tf: document.getElementById("m-tf").value,
      side: document.getElementById("m-side").value,
      entrySignal: document.getElementById("m-side").value,
      entryDate: document.getElementById("m-edate").value || todayStr(),
      entryPrice: Number(document.getElementById("m-eprice").value) || 0,
      qty: Math.max(1, parseInt(document.getElementById("m-qty").value, 10) || 1),
      isExited: exited,
      exitSignal: document.getElementById("m-xsig").value,
      exitDate: exited ? (document.getElementById("m-xdate").value || todayStr()) : "",
      exitPrice: exited ? (xpriceRaw !== "" ? Number(xpriceRaw) : (liveClose(ticker) || Number(document.getElementById("m-eprice").value))) : null,
      charges: Math.max(0, Number(document.getElementById("m-charges").value) || 0),
      notes: document.getElementById("m-notes").value.trim(),
      updatedAt: new Date().toISOString(),
    };
    const idx = state.trades.findIndex(t => t.id === obj.id);
    if (idx >= 0) { obj.createdAt = state.trades[idx].createdAt; state.trades[idx] = obj; }
    else { obj.createdAt = obj.updatedAt; state.trades.push(obj); }
    saveTrades();
    closeTradeModal();
    renderActivePage();
  });

  // Export JSON
  document.getElementById("tr-export-btn").addEventListener("click", () => {
    const payload = { version: 1, exportedAt: new Date().toISOString(), alloc: state.alloc, trades: state.trades };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `signal-trades-${todayStr()}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 500);
  });

  // Import JSON
  document.getElementById("tr-import-file").addEventListener("change", e => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const parsed = JSON.parse(String(reader.result));
        const incoming = Array.isArray(parsed) ? parsed : (Array.isArray(parsed.trades) ? parsed.trades : null);
        if (!incoming) throw new Error("Expected a trades JSON array or export file.");
        const merge = state.trades.length ? confirm("Click OK to MERGE with existing trades, or Cancel to REPLACE all trades.") : false;
        if (merge) {
          const byId = new Map(state.trades.map(t => [t.id, t]));
          for (const t of incoming) {
            if (!t || !t.ticker) continue;
            const id = t.id || ("tr_" + Math.random().toString(36).slice(2));
            byId.set(id, { ...t, id });
          }
          state.trades = [...byId.values()];
        } else {
          state.trades = incoming.filter(t => t && t.ticker);
        }
        if (parsed && parsed.alloc > 0) {
          saveAlloc(Number(parsed.alloc));
          document.getElementById("bt-alloc").value = state.alloc;
        }
        saveTrades();
        alert(`Imported ${incoming.length} trade(s). Total saved: ${state.trades.length}.`);
        renderActivePage();
      } catch (err) {
        alert("Import failed: " + err.message);
      }
      e.target.value = "";
    };
    reader.readAsText(file);
  });

  document.getElementById("tr-clear-btn").addEventListener("click", () => {
    if (!state.trades.length) return;
    if (confirm(`Delete all ${state.trades.length} logged trades from localStorage?`)) {
      state.trades = [];
      saveTrades();
      renderActivePage();
    }
  });

  document.getElementById("health-pill").addEventListener("click", openHealthModal);
  document.getElementById("health-modal-close").addEventListener("click", () => document.getElementById("health-modal").classList.remove("open"));
  document.getElementById("health-modal").addEventListener("click", e => { if (e.target.id === "health-modal") document.getElementById("health-modal").classList.remove("open"); });
  document.getElementById("health-copy-btn").addEventListener("click", () => {
    const h = computeHealthReport();
    const lines = [
      `Signal Diagnostics Report (${h.status.toUpperCase()})`,
      `Last scan: ${META.updated_ist || "N/A"} IST | Market: ${h.market.label} | Backtest: ${META.bt_updated || "N/A"} IST`,
      ...h.issues.map(i => `- [${i.severity.toUpperCase()}] ${i.title}: ${i.detail} | Fix: ${i.fix}`),
    ];
    if (navigator.clipboard) navigator.clipboard.writeText(lines.join("\n")).then(() => alert("Diagnostic report copied to clipboard."));
    else prompt("Copy diagnostic report:", lines.join(" | "));
  });
  document.getElementById("bt-edge-btn").addEventListener("click", () => {
    state.bt.edgeOnly = !state.bt.edgeOnly;
    state.bt.page = 1;
    renderBacktest();
  });

  // Delegated click & change handlers
  document.addEventListener("click", e => {
    const scChip = e.target.closest("[data-sc-chip]");
    if (scChip) {
      const val = scChip.dataset.scChip;
      const sel = document.getElementById("sc-sig");
      sel.value = (sel.value === val) ? "" : val;
      state.sc.page = 1;
      renderScreener();
      return;
    }
    const scChipJump = e.target.closest("[data-sc-chip-jump]");
    if (scChipJump) {
      document.getElementById("sc-sig").value = scChipJump.dataset.scChipJump;
      state.sc.page = 1;
      switchPage("screener");
      return;
    }
    const scBr = e.target.closest("[data-sc-breadth]");
    if (scBr) {
      const tf = scBr.dataset.scBreadth;
      state.prefs.focusTf = tf; savePrefs();
      document.getElementById("sc-tf").value = tf;
      state.sc.page = 1;
      renderScreener();
      return;
    }
    const jumpBt = e.target.closest("[data-jump-bt]");
    if (jumpBt) {
      const [tk, tf] = jumpBt.dataset.jumpBt.split("|");
      document.getElementById("bt-search").value = tk;
      document.getElementById("bt-sector").value = "";
      document.getElementById("bt-cap").value = "";
      state.bt.edgeOnly = false;
      state.bt.tf = tf || "BEST";
      document.getElementById("bt-tf").value = state.bt.tf;
      state.bt.page = 1;
      switchPage("backtest");
      return;
    }
    const jumpSc = e.target.closest("[data-jump-sc]");
    if (jumpSc) {
      document.getElementById("sc-search").value = jumpSc.dataset.jumpSc;
      document.getElementById("sc-sig").value = "";
      document.getElementById("sc-sector").value = "";
      document.getElementById("sc-cap").value = "";
      state.sc.page = 1;
      state.expandedSc.add(jumpSc.dataset.jumpSc);
      switchPage("screener");
      return;
    }
    const btSec = e.target.closest("[data-bt-sec]");
    if (btSec) {
      const el = document.getElementById("bt-sector");
      el.value = (el.value === btSec.dataset.btSec) ? "" : btSec.dataset.btSec;
      state.bt.page = 1;
      renderBacktest();
      return;
    }
    const uniSec = e.target.closest("[data-uni-sec]");
    if (uniSec) {
      const el = document.getElementById("uni-sector");
      el.value = (el.value === uniSec.dataset.uniSec) ? "" : uniSec.dataset.uniSec;
      state.uni.page = 1;
      renderUniverse();
      return;
    }
    const pgBtn = e.target.closest("[data-pg]");
    if (pgBtn && !pgBtn.disabled) {
      const k = pgBtn.dataset.pg, v = parseInt(pgBtn.dataset.val, 10);
      state[k].page = v;
      if (k === "sc") renderScreener();
      else if (k === "bt") renderBacktest();
      else if (k === "uni") renderUniverse();
      return;
    }

    const scSort = e.target.closest("[data-sc-sort]");
    if (scSort) {
      const k = scSort.dataset.scSort;
      state.sc.dir = state.sc.sort === k ? (state.sc.dir === "a" ? "d" : "a") : (k === "t" || k === "sig" ? "a" : "d");
      state.sc.sort = k;
      renderScreener();
      return;
    }

    const uniSort = e.target.closest("[data-uni-sort]");
    if (uniSort) {
      const k = uniSort.dataset.uniSort;
      state.uni.dir = state.uni.sort === k ? (state.uni.dir === "a" ? "d" : "a") : (k === "t" || k === "n" || k === "sec" ? "a" : "d");
      state.uni.sort = k;
      renderUniverse();
      return;
    }

    const btCard = e.target.closest("[data-bt-card]");
    if (btCard) {
      const tf = btCard.dataset.btCard;
      state.bt.tf = (state.bt.tf === tf) ? "BEST" : tf;
      document.getElementById("bt-tf").value = state.bt.tf;
      state.bt.page = 1;
      renderBacktest();
      return;
    }

    const expSc = e.target.closest("[data-exp-sc]");
    if (expSc) {
      const t = expSc.dataset.expSc;
      if (state.expandedSc.has(t)) state.expandedSc.delete(t); else state.expandedSc.add(t);
      renderScreener();
      return;
    }

    const expBt = e.target.closest("[data-exp-bt]");
    if (expBt) {
      const k = expBt.dataset.expBt;
      if (state.expandedBt.has(k)) {
        state.expandedBt.delete(k);
      } else {
        state.expandedBt.add(k);
        ensureBtTradesLoaded(k.split("|")[0]);
      }
      renderBacktest();
      return;
    }

    const openBtTf = e.target.closest("[data-open-bt-tf]");
    if (openBtTf) {
      const parts = openBtTf.dataset.openBtTf.split("|");
      const ticker = parts[0], tf = parts[1], rowKey = parts.slice(2).join("|");
      state.expandedBt.add(rowKey);
      state.selectedBtTf[rowKey] = tf;
      ensureBtTradesLoaded(ticker);
      renderBacktest();
      return;
    }

    const selBtTf = e.target.closest("[data-select-bt-tf]");
    if (selBtTf) {
      const parts = selBtTf.dataset.selectBtTf.split("|");
      const tfId = parts.pop();
      const rowKey = parts.join("|");
      const ticker = rowKey.split("|")[0];
      state.selectedBtTf[rowKey] = (state.selectedBtTf[rowKey] === tfId) ? null : tfId;
      if (state.selectedBtTf[rowKey]) ensureBtTradesLoaded(ticker);
      renderBacktest();
      return;
    }

    const bttrFilter = e.target.closest("[data-bttr-filter]");
    if (bttrFilter) {
      const [ticker, tf, f] = bttrFilter.dataset.bttrFilter.split("|");
      const ui = getBtTradeUi(ticker, tf);
      ui.filter = f; ui.page = 1;
      renderBacktest();
      return;
    }

    const bttrSort = e.target.closest("[data-bttr-sort]");
    if (bttrSort) {
      const [ticker, tf, col] = bttrSort.dataset.bttrSort.split("|");
      const ui = getBtTradeUi(ticker, tf);
      ui.dir = ui.sort === col ? (ui.dir === "a" ? "d" : "a") : (col === "idx" || col === "inTs" || col === "outTs" ? "a" : "d");
      ui.sort = col;
      renderBacktest();
      return;
    }

    const bttrPg = e.target.closest("[data-bttr-pg]");
    if (bttrPg && !bttrPg.disabled) {
      const [ticker, tf, p] = bttrPg.dataset.bttrPg.split("|");
      const ui = getBtTradeUi(ticker, tf);
      ui.page = parseInt(p, 10) || 1;
      renderBacktest();
      return;
    }

    const bttrModal = e.target.closest("[data-bttr-modal]");
    if (bttrModal) {
      const [ticker, tf] = bttrModal.dataset.bttrModal.split("|");
      state.btModal = { ticker, tf };
      document.getElementById("bt-modal-title").textContent = `Full Backtest Trade Log — ${ticker} (${tf})`;
      document.getElementById("bt-modal-body").innerHTML = renderBtTradesPanel(ticker, tf, true);
      document.getElementById("bt-trades-modal").classList.add("open");
      return;
    }

    const bttrCsv = e.target.closest("[data-bttr-csv]");
    if (bttrCsv) {
      const [ticker, tf] = bttrCsv.dataset.bttrCsv.split("|");
      exportBtTradesCsv(ticker, tf);
      return;
    }

    const bttrExp = e.target.closest("[data-bttr-exp]");
    if (bttrExp) {
      const [ticker, tf, idxStr] = bttrExp.dataset.bttrExp.split("|");
      const idx = parseInt(idxStr, 10);
      const ui = getBtTradeUi(ticker, tf);
      if (ui.expRows.has(idx)) ui.expRows.delete(idx); else ui.expRows.add(idx);
      renderBacktest();
      return;
    }

    const newTr = e.target.closest("[data-new-trade]");
    if (newTr) {
      const ticker = newTr.dataset.newTrade;
      state.trades.push(newTradeObj(ticker, state.prefs.focusTf, liveClose(ticker)));
      state.expandedSc.add(ticker);
      saveTrades();
      renderScreener();
      return;
    }

    const editTr = e.target.closest("[data-edit-trade]");
    if (editTr) {
      const tr = state.trades.find(t => t.id === editTr.dataset.editTrade);
      if (tr) openTradeModal(tr);
      return;
    }

    const delTr = e.target.closest("[data-del-trade]");
    if (delTr) {
      const tr = state.trades.find(t => t.id === delTr.dataset.delTrade);
      if (tr && confirm(`Delete trade for ${tr.ticker} (${tr.tf})?`)) {
        state.trades = state.trades.filter(t => t.id !== tr.id);
        saveTrades();
        renderActivePage();
      }
      return;
    }
  });

  // Delegated inline trade toggle & inline form field edits
  document.addEventListener("change", e => {
    const tgl = e.target.closest("[data-tr-toggle]");
    if (tgl) {
      const ticker = tgl.dataset.trToggle;
      if (tgl.checked) {
        state.trades.push(newTradeObj(ticker, state.prefs.focusTf, liveClose(ticker)));
        state.expandedSc.add(ticker);
        saveTrades();
        renderScreener();
      } else {
        const active = state.trades.find(t => t.ticker === ticker && !t.isExited);
        if (active) {
          if (confirm(`Mark active trade on ${ticker} as CLOSED @ live price ₹${num(liveClose(ticker))}?\n(Click Cancel to keep it open — use Delete inside the drawer to remove.)`)) {
            active.isExited = true;
            active.exitPrice = Number((liveClose(ticker) ?? active.entryPrice).toFixed(2));
            active.exitDate = todayStr();
            active.updatedAt = new Date().toISOString();
            state.expandedSc.add(ticker);
            saveTrades();
          }
        }
        renderScreener();
      }
      return;
    }

    const bttrSize = e.target.closest("[data-bttr-size]");
    if (bttrSize) {
      const [ticker, tf] = bttrSize.dataset.bttrSize.split("|");
      const ui = getBtTradeUi(ticker, tf);
      ui.size = parseInt(bttrSize.value, 10) || 50;
      ui.page = 1;
      renderBacktest();
      return;
    }

    const fld = e.target.closest("[data-tf-id]");
    if (fld) {
      const tr = state.trades.find(t => t.id === fld.dataset.tfId);
      if (!tr) return;
      const key = fld.dataset.field;
      if (key === "isExited") {
        tr.isExited = fld.checked;
        if (tr.isExited && (tr.exitPrice == null || tr.exitPrice === "")) {
          tr.exitPrice = Number((liveClose(tr.ticker) ?? tr.entryPrice).toFixed(2));
          tr.exitDate = tr.exitDate || todayStr();
        }
      } else if (key === "_cap") {
        const capVal = Math.max(0, Number(fld.value) || 0);
        if (tr.entryPrice > 0) tr.qty = Math.max(1, Math.round(capVal / tr.entryPrice));
      } else if (key === "entryPrice" || key === "exitPrice" || key === "charges") {
        tr[key] = Math.max(0, Number(fld.value) || 0);
      } else if (key === "qty") {
        tr.qty = Math.max(1, parseInt(fld.value, 10) || 1);
      } else {
        tr[key] = fld.value;
      }
      tr.updatedAt = new Date().toISOString();
      saveTrades();
      renderScreener();
    }
  });

  // ---------------- Lazy-load backtest summary (written by the Backtest workflow) ----------------
  const BT_SUMMARY_STATE = { status: "idle", err: "" };
  function loadBtSummary() {
    if (Object.keys(D.backtest || {}).length || !META.bt_summary_file) return;
    BT_SUMMARY_STATE.status = "loading";
    fetch(`${META.bt_summary_file}?_=${Date.now()}`)
      .then(res => {
        if (!res.ok) throw new Error(`HTTP ${res.status} (${META.bt_summary_file})`);
        return res.json();
      })
      .then(j => {
        D.backtest = (j && j.backtest) || {};
        META.bt_updated = (j && j.updated_ist) || "";
        META.bt_health = (j && j.health) || null;
        BT_SUMMARY_STATE.status = "ok";
        renderHealthHeader();
        renderActivePage();
      })
      .catch(err => {
        BT_SUMMARY_STATE.status = "error";
        BT_SUMMARY_STATE.err = err.message || String(err);
        renderHealthHeader();
        renderActivePage();
      });
  }

  // Boot
  initSelectors();
  renderHealthHeader();
  loadBtSummary();
  const initialHash = (location.hash || "").replace("#", "");
  switchPage(["screener","backtest","universe","trades"].includes(initialHash) ? initialHash : "screener");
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
    notify(alert_results)

    if RUN_MODE == "scan" and EMBED_BT_TRADES:
        # local file:// use: embed the latest stored backtest results into index.html
        stored = load_bt_summary()
        payload["backtest"] = stored.get("backtest", {})
        payload["backtest_trades"] = load_bt_trade_files()
        payload["meta"]["bt_updated"] = stored.get("updated_ist", "")
    elif RUN_MODE == "full":
        payload["meta"]["bt_updated"] = payload["meta"]["updated_ist"]
    # (scan mode without embedding: the dashboard fetches bt_summary.json itself)

    OUTPUT_HTML.write_text(build_html(payload), encoding="utf-8")
    elapsed = time.time() - t0
    size_kb = OUTPUT_HTML.stat().st_size / 1024
    log.info(
        "Wrote %s (%.1f KB) | %d ok, %d failed | %.1fs",
        OUTPUT_HTML, size_kb, len(payload["screener"]), len(payload["meta"]["failed"]), elapsed,
    )


if __name__ == "__main__":
    main()
