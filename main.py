"""
Automated stock screener.

Signal engine = Python port of the TradingView Pine strategy "Diagnostics - NEW (Fixed)":
  * 5 state-machine indicators (Momentum10/SMA10, ROC9/SMA10, MACD 12/26/9,
    TSI 25/13/13, RSI14/EMA14) -> BELOW/ABOVE SIGNAL -> EARLY / CROSS / EXPAND (+WEAK = 0 pts)
  * + Supertrend(3, 10), EMA50/200 alignment, ADX(14) >= 20 with DI+/DI-
  * score = min(points, 5);  BUY if buy>=3 and buy>sell;  SELL if sell>=2 and sell>buy
  * alerts fire on a NEW BUY / NEW SELL transition on the last closed bar

Flow: yfinance -> signals -> Telegram (requests) -> index.html
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yfinance as yf

# ----------------------------------------------------------------------------
# Config (env overridable)
# ----------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
TICKERS_FILE = BASE_DIR / "tickers.txt"
OUTPUT_HTML = Path(os.getenv("OUTPUT_HTML", BASE_DIR / "index.html"))
STATE_FILE = BASE_DIR / "alert_state.json"
UNIVERSE_FILE = BASE_DIR / "universe.csv"
TOP_PER_BUCKET = int(os.getenv("TOP_PER_BUCKET", "0") or 0)       # 0 = all rows
ONLY_PASSING_GATE = os.getenv("ONLY_PASSING_GATE", "0") == "1"    # ROE>10% & D/E<1.5
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

INTERVAL = os.getenv("INTERVAL", "1d")  # 1d, 1h, 30m, 15m, 5m ...
_DEFAULT_PERIOD = {"1d": "2y", "1h": "6mo", "60m": "6mo", "30m": "60d",
                   "15m": "60d", "5m": "30d", "1wk": "10y"}
PERIOD = os.getenv("PERIOD", _DEFAULT_PERIOD.get(INTERVAL, "1y"))
ALLOW_PARTIAL_BAR = os.getenv("ALLOW_PARTIAL_BAR", "0") == "1"  # 0 = signals on closed bars only
MIN_BARS = 60

# --- Strategy inputs (same defaults as the Pine script) ---
MIN_BUY_SCORE = 3
MIN_SELL_SCORE = 2
INCLUDE_EARLY_BUY = True
INCLUDE_EARLY_SELL = True
EMA_FAST, EMA_SLOW = 50, 200
ADX_LEN, ADX_MIN = 14, 20.0
ST_FACTOR, ST_ATR_PERIOD = 3.0, 10
SCORE_CAP = 5.0

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scanner")


# ----------------------------------------------------------------------------
# Tickers
# ----------------------------------------------------------------------------
def read_tickers() -> list[str]:
    """Prefer universe.csv (from build_universe.py); fall back to Tickers.txt."""
    if not UNIVERSE_FILE.exists():
        log.info("universe.csv not found - using Tickers.txt")
        return read_tickers_txt()

    df = pd.read_csv(UNIVERSE_FILE)
    if ONLY_PASSING_GATE and "passes_gate" in df:
        df = df[df["passes_gate"].astype(str).str.lower() == "true"]
    df = df.sort_values("score", ascending=False, na_position="last")
    if TOP_PER_BUCKET:
        df = df.groupby("bucket", sort=False).head(TOP_PER_BUCKET)   # top N of LARGE / MID / SMALL
    tickers = df["ticker"].dropna().astype(str).str.strip().str.upper()
    return list(dict.fromkeys(tickers))


# ----------------------------------------------------------------------------
# 1. Fetch data
# ----------------------------------------------------------------------------
_BAR_DELTA = {"1m": "1min", "2m": "2min", "5m": "5min", "15m": "15min", "30m": "30min",
              "60m": "60min", "90m": "90min", "1h": "60min"}


def drop_open_bar(df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Remove the still-forming last bar so signals are evaluated on closed bars (Pine: bar close)."""
    if ALLOW_PARTIAL_BAR or df.empty:
        return df
    idx = df.index
    now = pd.Timestamp.now(tz="UTC")
    if interval in _BAR_DELTA:
        start = idx[-1] if idx.tz is not None else idx[-1].tz_localize("UTC")
        if start + pd.Timedelta(_BAR_DELTA[interval]) > now:
            return df.iloc[:-1]
    elif interval == "1d":
        tz = idx.tz or timezone.utc
        local_now = now.tz_convert(tz)
        if idx[-1].date() == local_now.date() and local_now.hour < 16:
            return df.iloc[:-1]
    return df


def fetch_data(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """Batch download OHLCV. auto_adjust=False -> split-adjusted only, like TradingView."""
    raw = yf.download(
        tickers, period=PERIOD, interval=INTERVAL, group_by="ticker",
        auto_adjust=False, threads=True, progress=False,
    )
    out: dict[str, pd.DataFrame] = {}
    if raw is None or raw.empty:
        return out
    for t in tickers:
        try:
            df = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
            df = drop_open_bar(df, INTERVAL)
            if len(df) >= MIN_BARS:
                out[t] = df.copy()
            else:
                log.warning("%s: not enough bars (%d)", t, len(df))
        except KeyError:
            log.warning("%s: no data returned", t)
    return out


# ----------------------------------------------------------------------------
# 2. Pine-compatible indicator helpers
# ----------------------------------------------------------------------------
def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()          # Pine ta.ema


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n).mean()                          # Pine ta.sma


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
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()],
                   axis=1).max(axis=1, skipna=True)
    if not handle_na:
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


# ----------------------------------------------------------------------------
# 3. State engine (port of f_indicator_state)
# ----------------------------------------------------------------------------
STATE_ORDER = ["CROSS_BUY", "EXPAND_BUY", "EARLY_BUY", "WEAK_BUY",
               "CROSS_SELL", "EXPAND_SELL", "EARLY_SELL", "WEAK_SELL"]

SHORT_STATE = {
    "EARLY_BUY": "BUY [EARLY]", "CROSS_BUY": "BUY [CROSS]", "EXPAND_BUY": "BUY [EXPANDING]",
    "WEAK_BUY": "NONE [BULL WEAKENING]", "EARLY_SELL": "SELL [EARLY]",
    "CROSS_SELL": "SELL [CROSS]", "EXPAND_SELL": "SELL [EXPANDING]",
    "WEAK_SELL": "NONE [BEAR WEAKENING]", "NONE": "NONE",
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

    conds = [cross_buy, expand_buy, early_buy, weak_buy,
             cross_sell, expand_sell, early_sell, weak_sell]
    return pd.Series(np.select(conds, STATE_ORDER, default="NONE"), index=v.index)


def buy_pts(state: pd.Series) -> pd.Series:
    ok = ["CROSS_BUY", "EXPAND_BUY"] + (["EARLY_BUY"] if INCLUDE_EARLY_BUY else [])
    return state.isin(ok).astype(float)


def sell_pts(state: pd.Series) -> pd.Series:
    ok = ["CROSS_SELL", "EXPAND_SELL"] + (["EARLY_SELL"] if INCLUDE_EARLY_SELL else [])
    return state.isin(ok).astype(float)


# ----------------------------------------------------------------------------
# 4. Signals for one ticker
# ----------------------------------------------------------------------------
def compute_signals(df: pd.DataFrame) -> pd.DataFrame:
    c = df["Close"]
    out = pd.DataFrame(index=df.index)
    out["Close"] = c

    # Momentum 10 / SMA 10
    mom = c.diff(10)
    states = {"Momentum": indicator_state(mom, sma(mom, 10))}
    # ROC 9 / SMA 10
    roc = 100 * (c - c.shift(9)) / c.shift(9)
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
    ema_buy, ema_sell = (c > ema_f) & (ema_f > ema_s), (c < ema_f) & (ema_f < ema_s)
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
    buy_score, sell_score = raw_buy.clip(upper=SCORE_CAP), raw_sell.clip(upper=SCORE_CAP)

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


def summarize(ticker: str, sig: pd.DataFrame) -> dict:
    last, prev = sig.iloc[-1], sig.iloc[-2]
    ind_cols = ["Momentum", "ROC", "MACD", "TSI", "RSI"]
    inds: list[dict] = []
    for name in ind_cols:
        st = last[f"{name}_state"]
        reason = STATE_REASON[st]
        if name == "MACD" and st == "EXPAND_BUY" and last["MACD_hist"] > prev["MACD_hist"]:
            reason = "Above signal with expanding positive histogram"
        if name == "MACD" and st == "EXPAND_SELL" and last["MACD_hist"] < prev["MACD_hist"]:
            reason = "Below signal with expanding negative histogram"
        inds.append({"name": name, "label": SHORT_STATE[st], "reason": reason})
    inds.append({"name": "Supertrend", "label": last["Supertrend_state"], "reason": ""})
    inds.append({"name": "EMA50/200", "label": last["EMA_state"], "reason": ""})
    inds.append({"name": "ADX", "label": f"{last['ADX_state']} ({last['ADX']:.1f})", "reason": ""})
    return {
        "ticker": ticker,
        "bar_ts": str(sig.index[-1]),
        "close": float(last["Close"]),
        "change_pct": float((last["Close"] / prev["Close"] - 1) * 100),
        "signal": last["signal"],
        "new_signal": last["new_signal"],
        "buy_score": float(last["buy_score"]),
        "sell_score": float(last["sell_score"]),
        "bars_since": None if pd.isna(last["bars_since"]) else int(last["bars_since"]),
        "rsi": float(last["RSI"]) if pd.notna(last["RSI"]) else float("nan"),
        "inds": inds,
    }


# ----------------------------------------------------------------------------
# 5. Telegram (de-duplicated per ticker/signal/bar)
# ----------------------------------------------------------------------------
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))


def send_telegram(text: str) -> bool:
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        log.warning("Telegram credentials missing - skipping notification")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(text), 4000):  # Telegram limit 4096 chars
        try:
            r = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": text[i:i + 4000],
                                         "parse_mode": "HTML"}, timeout=15)
            r.raise_for_status()
        except requests.RequestException as exc:
            log.error("Telegram send failed: %s", exc)
            return False
    return True


def notify(results: list[dict]) -> None:
    state = load_state()
    blocks: list[str] = []
    sent_keys: dict[str, str] = {}
    for r in results:
        sig = r["new_signal"]
        if not sig:
            continue
        key = f"{r['ticker']}|{sig}"
        if state.get(key) == r["bar_ts"]:
            continue  # already notified for this bar
        icon = "🟢" if sig == "BUY" else "🔴"
        detail = ", ".join(f"{i['name']}: {i['label']}" for i in r["inds"])
        blocks.append(
            f"{icon} <b>{html.escape(r['ticker'])}</b> {sig} @ {r['close']:.2f}\n"
            f"Score BUY {r['buy_score']:.0f} | SELL {r['sell_score']:.0f}  ({html.escape(r['bar_ts'])})\n"
            f"<i>{html.escape(detail)}</i>"
        )
        sent_keys[key] = r["bar_ts"]
    if not blocks:
        log.info("No new BUY/SELL signals")
        return
    if send_telegram("📈 <b>Signal alerts</b>\n\n" + "\n\n".join(blocks)):
        state.update(sent_keys)
        save_state(state)


# ----------------------------------------------------------------------------
# 6. HTML report
# ----------------------------------------------------------------------------
def _cls(label: str) -> str:
    return "buy" if label.startswith("BUY") else "sell" if label.startswith("SELL") else "none"


def build_html(results: list[dict], failed: list[str]) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    order = {"BUY": 0, "SELL": 1, "NONE": 2}
    rows = []
    for r in sorted(results, key=lambda x: (not x["new_signal"], order[x["signal"]],
                                            -max(x["buy_score"], x["sell_score"]), x["ticker"])):
        chg_cls = "buy" if r["change_pct"] >= 0 else "sell"
        new = f"<span class='badge {_cls(r['new_signal'])}'>NEW {r['new_signal']}</span>" if r["new_signal"] else ""
        cells = "".join(
            f"<td class='{_cls(i['label'])}' title='{html.escape(i['reason'])}'>{html.escape(i['label'])}</td>"
            for i in r["inds"]
        )
        bars = "N/A" if r["bars_since"] is None else r["bars_since"]
        rows.append(
            f"<tr><td><b>{html.escape(r['ticker'])}</b></td><td>{r['close']:.2f}</td>"
            f"<td class='{chg_cls}'>{r['change_pct']:+.2f}%</td>"
            f"<td class='{_cls(r['signal'])}'><b>{r['signal']}</b> {new}</td>"
            f"<td>{r['buy_score']:.0f}</td><td>{r['sell_score']:.0f}</td><td>{bars}</td>"
            f"{cells}<td class='muted'>{html.escape(r['bar_ts'])}</td></tr>"
        )
    ind_heads = "".join(f"<th>{n}</th>" for n in
                        ["Momentum", "ROC", "MACD", "TSI", "RSI", "Supertrend", "EMA50/200", "ADX"])
    failed_html = f"<p class='muted'>No data for: {html.escape(', '.join(failed))}</p>" if failed else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stock Screener</title>
<style>
 body{{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:24px;background:#fafafa;color:#222}}
 h1{{margin-bottom:4px}} .muted{{color:#777;font-size:.85em}}
 .wrap{{overflow-x:auto}}
 table{{border-collapse:collapse;width:100%;background:#fff;box-shadow:0 1px 3px #0002;font-size:.9em}}
 th,td{{padding:7px 9px;text-align:center;border-bottom:1px solid #eee;white-space:nowrap}}
 th{{background:#1f2937;color:#fff;cursor:pointer;position:sticky;top:0}}
 td:first-child,th:first-child{{text-align:left}}
 .buy{{color:#0a7d33}} .sell{{color:#c62828}} .none{{color:#888}}
 td.buy,td.sell{{font-weight:600}}
 .badge{{padding:1px 6px;border-radius:8px;font-size:.75em;color:#fff;margin-left:4px}}
 .badge.buy{{background:#0a7d33}} .badge.sell{{background:#c62828}}
 tr:hover{{background:#f1f5f9}}
</style></head><body>
<h1>Stock Screener</h1>
<p class="muted">Updated {now} &middot; interval {html.escape(INTERVAL)} &middot; {len(results)} tickers
 &middot; BUY needs score &ge; {MIN_BUY_SCORE}, SELL needs score &ge; {MIN_SELL_SCORE} &middot; hover a state for the reason &middot; click a header to sort</p>
<div class="wrap"><table id="t"><thead><tr>
<th>Ticker</th><th>Close</th><th>Chg</th><th>Signal</th><th>Buy</th><th>Sell</th><th>Bars since</th>
{ind_heads}<th>Bar</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
{failed_html}
<p class="muted">Data via Yahoo Finance. For information only, not financial advice.</p>
<script>
document.querySelectorAll('#t th').forEach((th,i)=>th.addEventListener('click',()=>{{
 const tb=document.querySelector('#t tbody'),rows=[...tb.rows],dir=th.dataset.d=th.dataset.d==='a'?'d':'a';
 const v=r=>{{const s=r.cells[i].innerText.trim();const n=parseFloat(s.replace('%',''));return isNaN(n)?s:n}};
 rows.sort((a,b)=>{{const x=v(a),y=v(b);return (x>y?1:x<y?-1:0)*(dir==='a'?1:-1)}});
 rows.forEach(r=>tb.appendChild(r));
}}));
</script></body></html>"""


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main() -> None:
    tickers = read_tickers()
    log.info("Loaded %d tickers | interval=%s period=%s", len(tickers), INTERVAL, PERIOD)
    data = fetch_data(tickers)
    failed = [t for t in tickers if t not in data]

    results: list[dict] = []
    for t, df in data.items():
        try:
            results.append(summarize(t, compute_signals(df)))
        except Exception as exc:  # one bad ticker must not kill the run
            log.exception("%s: signal calc failed: %s", t, exc)
            failed.append(t)

    notify(results)
    OUTPUT_HTML.write_text(build_html(results, failed), encoding="utf-8")
    log.info("Wrote %s (%d ok, %d failed)", OUTPUT_HTML, len(results), len(failed))


if __name__ == "__main__":
    main()
