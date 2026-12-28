"""Precious Metals (Gold & Silver) macro drivers, ETFs, and cached RSS news fetcher."""
from __future__ import annotations

import json
import math
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

import pandas as pd
import requests
import yfinance as yf

from . import config
from .backtest import compact_tf_summary
from .data import extract_ticker_df, load_ohlcv_cache, save_ohlcv_cache
from .indicators import compute_signals, ema, pine_dmi, pine_rsi, rma, true_range

_TROY_OZ_GRAMS = 31.1034768
_METALS_CACHE_NAME = "metals_1d"
_METALS_PERIOD = "2y"
_METALS_SYMBOLS = [
    "GC=F", "SI=F", "INR=X", "DX-Y.NYB", "^TNX", "CL=F", "^GSPC", "^VIX", "^NSEI", "HG=F",
    "GOLDBEES.NS", "SILVERBEES.NS",
]

_FALLBACK_GOLD_NEWS: list[dict[str, Any]] = [
    {
        "title": "Higher-for-Longer Fed Policy Pressures Non-Yielding Bullion",
        "source": "Macro Briefing",
        "date": "2026-12-27",
        "cat": "Fed & Rates",
        "sentiment": "bearish",
        "summary": "Sticky inflation readings have kept extended-pause pricing elevated, pushing US Treasury yields and real rates higher — raising the opportunity cost of holding gold.",
        "url": "",
        "is_fallback": True,
    },
    {
        "title": "US Dollar Index Strength Weighs on USD Spot Gold",
        "source": "Macro Briefing",
        "date": "2026-12-26",
        "cat": "USD & Yields",
        "sentiment": "bearish",
        "summary": "A firm DXY acts as a near-term headwind for COMEX gold in USD terms, though INR weakness cushions domestic Indian prices.",
        "url": "",
        "is_fallback": True,
    },
    {
        "title": "Emerging-Market Central Banks Keep Diversifying Reserves into Gold",
        "source": "World Gold Council",
        "date": "2026-12-22",
        "cat": "Central Banks",
        "sentiment": "bullish",
        "summary": "Persistent sovereign accumulation provides a structural floor below gold despite western ETF outflows and restrictive global monetary liquidity.",
        "url": "",
        "is_fallback": True,
    },
    {
        "title": "India Customs Duty & GST Shape Domestic Landed Premium",
        "source": "India Policy",
        "date": "2026-12-20",
        "cat": "India / Policy",
        "sentiment": "mixed",
        "summary": "Physical gold in India trades above raw USD-to-INR spot once customs duty and GST are applied.",
        "url": "",
        "is_fallback": True,
    },
]

_FALLBACK_SILVER_NEWS: list[dict[str, Any]] = [
    {
        "title": "Global Silver Faces Ongoing Structural Supply Deficit",
        "source": "Silver Institute",
        "date": "2026-12-26",
        "cat": "Industrial / Solar",
        "sentiment": "bullish",
        "summary": "Industrial demand continues to pressure flat mine production (most silver is mined as a byproduct of copper, lead, and zinc).",
        "url": "",
        "is_fallback": True,
    },
    {
        "title": "Solar PV Thrifting Moderates Peak Silver Loading per Panel",
        "source": "Industrial Metals",
        "date": "2026-12-23",
        "cat": "Industrial / Solar",
        "sentiment": "mixed",
        "summary": "Price spikes push solar manufacturers to reduce silver paste per cell, moderating incremental growth even as total global solar capacity expands.",
        "url": "",
        "is_fallback": True,
    },
    {
        "title": "Gold-to-Silver Ratio Guides Relative Value Allocation",
        "source": "Metals Strategy",
        "date": "2026-12-24",
        "cat": "USD & Yields",
        "sentiment": "neutral",
        "summary": "Elevated GSR readings historically indicate silver is relatively inexpensive versus gold, though volatility remains 2–3x higher.",
        "url": "",
        "is_fallback": True,
    },
    {
        "title": "India Silver Import Duty & GST Elevate Retail Per-Kg Cost",
        "source": "India Policy",
        "date": "2026-12-20",
        "cat": "India / Policy",
        "sentiment": "mixed",
        "summary": "Domestic silver prices reflect international spot converted at USD/INR plus import duty and GST, making liquid ETFs efficient for large core allocations.",
        "url": "",
        "is_fallback": True,
    },
]


def sanitize_url(raw_url: str) -> str:
    """Allow only absolute http/https URLs (defense-in-depth against javascript:/data: links)."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return url
    return ""


def _classify_metal_news(title: str) -> tuple[str, str]:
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


def _fetch_rss_news(query: str, metal: str, limit: int = 8) -> list[dict[str, Any]]:
    """Fetch recent headlines via Google News RSS using stdlib XML parsing."""
    url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    items: list[dict[str, Any]] = []
    try:
        resp = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0 (compatible; SignalDashboard/1.0)"})
        if resp.status_code != 200 or not resp.text:
            return []
        root = ET.fromstring(resp.text)
        for el in root.findall("./channel/item")[:limit]:
            raw_title = (el.findtext("title") or "").strip()
            link = sanitize_url(el.findtext("link") or "")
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
            cat, sent = _classify_metal_news(title)
            items.append({
                "title": title,
                "source": source,
                "date": date_str,
                "cat": cat,
                "sentiment": sent,
                "summary": "",
                "url": link,
                "is_fallback": False,
            })
    except Exception as exc:
        config.log.warning("Metals RSS news fetch failed (%s): %s", metal, exc)
    return items


def _news_cache_path() -> Path:
    return config.CACHE_DIR / "metals_news.json"


def _load_news_cached() -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, bool]:
    """Load cached RSS headlines when fresh; otherwise fetch live and update cache."""
    ttl_s = config.METALS_CACHE_TTL_MIN * 60
    cp = _news_cache_path()
    if ttl_s > 0 and cp.exists():
        try:
            cached = json.loads(cp.read_text(encoding="utf-8"))
            age_s = time.time() - float(cached.get("saved_at_ts") or 0)
            if age_s < ttl_s:
                g = cached.get("gold") or []
                s = cached.get("silver") or []
                g_fb = bool(cached.get("gold_is_fallback", False))
                s_fb = bool(cached.get("silver_is_fallback", False))
                if g and s:
                    return g, s, g_fb, s_fb
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    gold_live = _fetch_rss_news("gold price macro Fed central bank OR bullion", "gold", limit=8)
    silver_live = _fetch_rss_news("silver price industrial solar deficit OR bullion", "silver", limit=8)
    g_fb = not bool(gold_live)
    s_fb = not bool(silver_live)
    gold_out = gold_live if gold_live else _FALLBACK_GOLD_NEWS
    silver_out = silver_live if silver_live else _FALLBACK_SILVER_NEWS

    # Only cache when at least one live feed succeeded (so transient RSS failures retry next run)
    if not (g_fb and s_fb) and ttl_s > 0:
        try:
            config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps({
                "saved_at_ts": time.time(),
                "gold": gold_out,
                "silver": silver_out,
                "gold_is_fallback": g_fb,
                "silver_is_fallback": s_fb,
            }, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return gold_out, silver_out, g_fb, s_fb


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
    idxs = list(range(0, len(s), step))
    if idxs[-1] != len(s) - 1:
        idxs.append(len(s) - 1)
    pts = []
    for i in idxs:
        ts = s.index[i]
        d = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else str(ts)[:10]
        pts.append([d, round(float(s.iloc[i]), 3)])
    return pts


def _metal_stats(
    df: pd.DataFrame | None, ticker: str, etf_df: pd.DataFrame | None = None, etf_ticker: str = ""
) -> dict[str, Any] | None:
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
            sm = compact_tf_summary(compute_signals(df), "1D")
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


def _load_metals_frames() -> dict[str, pd.DataFrame]:
    """Load cached metals OHLCV if fresh within METALS_CACHE_TTL_MIN, else download and save."""
    ttl_s = config.METALS_CACHE_TTL_MIN * 60
    if not config.FULL_REFRESH and ttl_s > 0:
        cached, meta = load_ohlcv_cache(_METALS_CACHE_NAME, _METALS_PERIOD)
        if cached and meta.get("saved_at"):
            try:
                saved_at = datetime.fromisoformat(str(meta["saved_at"]))
                age_s = (datetime.now(timezone.utc) - saved_at).total_seconds()
                if age_s < ttl_s:
                    config.log.info("[metals] reused %d cached symbols (age %.0fm < %dm)", len(cached), age_s / 60, config.METALS_CACHE_TTL_MIN)
                    return cached
            except Exception:
                pass

    try:
        raw = yf.download(
            tickers=" ".join(_METALS_SYMBOLS),
            period=_METALS_PERIOD,
            interval="1d",
            group_by="ticker",
            auto_adjust=True,
            threads=True,
            progress=False,
        )
    except Exception as exc:
        config.log.warning("Metals yfinance download failed: %s", exc)
        return {}

    frames: dict[str, pd.DataFrame] = {}
    for sym in _METALS_SYMBOLS:
        df = extract_ticker_df(raw, sym, single=(len(_METALS_SYMBOLS) == 1))
        if df is not None and not df.empty:
            frames[sym] = df
    if frames:
        save_ohlcv_cache(_METALS_CACHE_NAME, _METALS_PERIOD, frames, datetime.now(timezone.utc).isoformat())
    return frames


def fetch_metals_data() -> dict[str, Any] | None:
    """Fetch live Gold, Silver, Gold/Silver ratio, macro drivers, ETFs & cached news headlines."""
    if not config.FETCH_METALS:
        return None
    t0 = time.time()
    frames = _load_metals_frames()
    gold_stats = _metal_stats(frames.get("GC=F"), "GC=F", frames.get("GOLDBEES.NS"), "GOLDBEES.NS")
    silver_stats = _metal_stats(frames.get("SI=F"), "SI=F", frames.get("SILVERBEES.NS"), "SILVERBEES.NS")
    if not gold_stats or not silver_stats:
        config.log.warning("Metals fetch incomplete (gold=%s, silver=%s) — skipping metals update", bool(gold_stats), bool(silver_stats))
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

    gold_news, silver_news, gold_is_fb, silver_is_fb = _load_news_cached()
    now_ist = datetime.now(timezone.utc).astimezone(config.IST).strftime("%Y-%m-%d %H:%M")

    result = {
        "updated_ist": now_ist,
        "source": "live",
        "troy_oz_g": _TROY_OZ_GRAMS,
        "india_duty_pct": config.METALS_INDIA_DUTY_PCT,
        "india_gst_pct": config.METALS_INDIA_GST_PCT,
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
            "gold": gold_news,
            "silver": silver_news,
        },
        "news_is_fallback": {
            "gold": gold_is_fb,
            "silver": silver_is_fb,
        },
    }
    config.log.info(
        "Fetched metals data in %.1fs | Gold $%.1f | Silver $%.2f | GSR %.2f | USD/INR %.2f | News G:%d%s S:%d%s",
        time.time() - t0, gold_stats["price_usd"], silver_stats["price_usd"], gsr_cur,
        result["usd_inr"]["price"] or 0.0,
        len(gold_news), " (fallback)" if gold_is_fb else "",
        len(silver_news), " (fallback)" if silver_is_fb else "",
    )
    return result
