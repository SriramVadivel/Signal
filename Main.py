"""Automated stock screener: yfinance -> indicators -> Telegram alerts -> HTML report."""
from __future__ import annotations

import html
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
TICKERS_FILE = BASE_DIR / "Tickers.txt"
OUTPUT_HTML = Path(os.getenv("OUTPUT_HTML", BASE_DIR / "index.html"))
STATE_FILE = BASE_DIR / "alert_state.json"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

HISTORY_PERIOD = "1y"       # need >200 bars for the 200-day SMA
RSI_PERIOD = 14
RSI_OVERSOLD, RSI_OVERBOUGHT = 30, 70
VOLUME_SPIKE = 2.0          # x 20-day average volume

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("scanner")


# ----------------------------------------------------------------------------
# 0. Tickers
# ----------------------------------------------------------------------------
def read_tickers(path: Path = TICKERS_FILE) -> list[str]:
    """One or more symbols per line; commas/spaces allowed; '#' starts a comment."""
    tickers: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0]
        tickers += [t.strip().upper() for t in re.split(r"[,\s;]+", line) if t.strip()]
    return list(dict.fromkeys(tickers))  # de-duplicate, keep order


# ----------------------------------------------------------------------------
# 1. Fetch data
# ----------------------------------------------------------------------------
def fetch_data(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """Download daily OHLCV for all tickers in one batch; return {ticker: DataFrame}."""
    raw = yf.download(
        tickers,
        period=HISTORY_PERIOD,
        interval="1d",
        group_by="ticker",
        auto_adjust=True,
        threads=True,
        progress=False,
    )
    out: dict[str, pd.DataFrame] = {}
    if raw is None or raw.empty:
        return out
    for t in tickers:
        try:
            df = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
            df = df.dropna(subset=["Close"])
            if len(df) >= 35:  # minimum for MACD(26)+signal(9)
                out[t] = df.copy()
            else:
                log.warning("%s: not enough data (%d rows)", t, len(df))
        except KeyError:
            log.warning("%s: no data returned", t)
    return out


# ----------------------------------------------------------------------------
# 2. Indicators
# ----------------------------------------------------------------------------
def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    close = df["Close"]

    # RSI (Wilder smoothing)
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / RSI_PERIOD, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / RSI_PERIOD, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    df["RSI"] = 100 - 100 / (1 + rs)

    # MACD 12/26/9
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_signal"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_hist"] = df["MACD"] - df["MACD_signal"]

    # Moving averages
    df["SMA20"] = close.rolling(20).mean()
    df["SMA50"] = close.rolling(50).mean()
    df["SMA200"] = close.rolling(200).mean()

    # Bollinger Bands (20, 2)
    std20 = close.rolling(20).std()
    df["BB_upper"] = df["SMA20"] + 2 * std20
    df["BB_lower"] = df["SMA20"] - 2 * std20

    # Volume ratio vs 20-day average
    df["Vol_ratio"] = df["Volume"] / df["Volume"].rolling(20).mean()
    return df


# ----------------------------------------------------------------------------
# 3. Alert conditions
# ----------------------------------------------------------------------------
def check_alerts(df: pd.DataFrame) -> list[str]:
    last, prev = df.iloc[-1], df.iloc[-2]
    alerts: list[str] = []

    if prev["MACD"] <= prev["MACD_signal"] and last["MACD"] > last["MACD_signal"]:
        alerts.append("MACD bullish crossover")
    if prev["MACD"] >= prev["MACD_signal"] and last["MACD"] < last["MACD_signal"]:
        alerts.append("MACD bearish crossover")

    if pd.notna(last["RSI"]):
        if last["RSI"] < RSI_OVERSOLD:
            alerts.append(f"RSI oversold ({last['RSI']:.1f})")
        elif last["RSI"] > RSI_OVERBOUGHT:
            alerts.append(f"RSI overbought ({last['RSI']:.1f})")

    if pd.notna(last["SMA200"]) and pd.notna(prev["SMA200"]):
        if prev["SMA50"] <= prev["SMA200"] and last["SMA50"] > last["SMA200"]:
            alerts.append("Golden cross (SMA50 > SMA200)")
        if prev["SMA50"] >= prev["SMA200"] and last["SMA50"] < last["SMA200"]:
            alerts.append("Death cross (SMA50 < SMA200)")

    if pd.notna(last["BB_upper"]):
        if last["Close"] > last["BB_upper"]:
            alerts.append("Close above upper Bollinger Band")
        elif last["Close"] < last["BB_lower"]:
            alerts.append("Close below lower Bollinger Band")

    if pd.notna(last["Vol_ratio"]) and last["Vol_ratio"] >= VOLUME_SPIKE:
        alerts.append(f"Volume spike ({last['Vol_ratio']:.1f}x avg)")

    return alerts


def trend_label(row: pd.Series) -> str:
    if pd.isna(row["SMA200"]):
        return "n/a"
    if row["Close"] > row["SMA50"] > row["SMA200"]:
        return "Uptrend"
    if row["Close"] < row["SMA50"] < row["SMA200"]:
        return "Downtrend"
    return "Mixed"


# ----------------------------------------------------------------------------
# 4. Telegram (with de-duplication so hourly runs don't repeat the same alert)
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
    # Telegram limit is 4096 chars per message
    chunks = [text[i : i + 4000] for i in range(0, len(text), 4000)]
    for chunk in chunks:
        try:
            r = requests.post(
                url,
                data={"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "HTML"},
                timeout=15,
            )
            r.raise_for_status()
        except requests.RequestException as exc:
            log.error("Telegram send failed: %s", exc)
            return False
    return True


def notify(results: list[dict]) -> None:
    state = load_state()
    new_lines: list[str] = []
    new_keys: dict[str, str] = {}

    for r in results:
        for alert in r["alerts"]:
            key = f"{r['ticker']}|{alert.split(' (')[0]}"
            marker = r["bar_date"]  # same signal on same bar date => already sent
            if state.get(key) != marker:
                new_keys[key] = marker
                new_lines.append(
                    f"• <b>{html.escape(r['ticker'])}</b> ${r['close']:.2f}: {html.escape(alert)}"
                )

    if not new_lines:
        log.info("No new alerts")
        return
    msg = "📈 <b>Stock alerts</b>\n" + "\n".join(new_lines)
    if send_telegram(msg):
        state.update(new_keys)
        save_state(state)


# ----------------------------------------------------------------------------
# 5. HTML report
# ----------------------------------------------------------------------------
def build_html(results: list[dict], failed: list[str]) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    rows = []
    for r in sorted(results, key=lambda x: (-len(x["alerts"]), x["ticker"])):
        rsi = r["rsi"]
        rsi_cls = "bad" if rsi > RSI_OVERBOUGHT else "good" if rsi < RSI_OVERSOLD else ""
        chg_cls = "good" if r["change_pct"] >= 0 else "bad"
        hist_cls = "good" if r["macd_hist"] >= 0 else "bad"
        alerts = "<br>".join(html.escape(a) for a in r["alerts"]) or "—"
        rows.append(
            f"<tr><td><b>{html.escape(r['ticker'])}</b></td>"
            f"<td>{r['close']:.2f}</td>"
            f"<td class='{chg_cls}'>{r['change_pct']:+.2f}%</td>"
            f"<td class='{rsi_cls}'>{rsi:.1f}</td>"
            f"<td>{r['macd']:.3f}</td><td>{r['macd_signal']:.3f}</td>"
            f"<td class='{hist_cls}'>{r['macd_hist']:+.3f}</td>"
            f"<td>{r['trend']}</td><td>{r['vol_ratio']:.1f}x</td>"
            f"<td>{alerts}</td></tr>"
        )
    failed_html = (
        f"<p class='muted'>No data for: {html.escape(', '.join(failed))}</p>" if failed else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stock Screener</title>
<style>
 body{{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:24px;background:#fafafa;color:#222}}
 h1{{margin-bottom:4px}} .muted{{color:#777;font-size:.9em}}
 .wrap{{overflow-x:auto}}
 table{{border-collapse:collapse;width:100%;background:#fff;box-shadow:0 1px 3px #0002}}
 th,td{{padding:8px 10px;text-align:right;border-bottom:1px solid #eee;white-space:nowrap}}
 th{{background:#1f2937;color:#fff;cursor:pointer;position:sticky;top:0}}
 td:first-child,th:first-child,td:last-child,th:last-child{{text-align:left}}
 td:last-child{{white-space:normal;min-width:200px}}
 .good{{color:#0a7d33;font-weight:600}} .bad{{color:#c62828;font-weight:600}}
 tr:hover{{background:#f1f5f9}}
</style></head><body>
<h1>Stock Screener</h1>
<p class="muted">Updated {now} &middot; {len(results)} tickers &middot; click a header to sort</p>
<div class="wrap"><table id="t"><thead><tr>
<th>Ticker</th><th>Close</th><th>Day %</th><th>RSI</th><th>MACD</th><th>Signal</th>
<th>Hist</th><th>Trend</th><th>Vol</th><th>Alerts</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
{failed_html}
<p class="muted">Data via Yahoo Finance. For information only, not financial advice.</p>
<script>
document.querySelectorAll('#t th').forEach((th,i)=>th.addEventListener('click',()=>{{
 const tb=document.querySelector('#t tbody'),rows=[...tb.rows],dir=th.dataset.d=th.dataset.d==='a'?'d':'a';
 const v=r=>{{const s=r.cells[i].innerText.replace(/[%x+]/g,'');const n=parseFloat(s);return isNaN(n)?s:n}};
 rows.sort((a,b)=>{{const x=v(a),y=v(b);return (x>y?1:x<y?-1:0)*(dir==='a'?1:-1)}});
 rows.forEach(r=>tb.appendChild(r));
}}));
</script></body></html>"""


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main() -> None:
    tickers = read_tickers()
    log.info("Loaded %d tickers", len(tickers))

    data = fetch_data(tickers)
    failed = [t for t in tickers if t not in data]

    results: list[dict] = []
    for t, df in data.items():
        df = add_indicators(df)
        last, prev = df.iloc[-1], df.iloc[-2]
        results.append(
            {
                "ticker": t,
                "bar_date": df.index[-1].strftime("%Y-%m-%d"),
                "close": float(last["Close"]),
                "change_pct": float((last["Close"] / prev["Close"] - 1) * 100),
                "rsi": float(last["RSI"]),
                "macd": float(last["MACD"]),
                "macd_signal": float(last["MACD_signal"]),
                "macd_hist": float(last["MACD_hist"]),
                "vol_ratio": float(last["Vol_ratio"]) if pd.notna(last["Vol_ratio"]) else 0.0,
                "trend": trend_label(last),
                "alerts": check_alerts(df),
            }
        )

    notify(results)
    OUTPUT_HTML.write_text(build_html(results, failed), encoding="utf-8")
    log.info("Wrote %s (%d results, %d failed)", OUTPUT_HTML, len(results), len(failed))


if __name__ == "__main__":
    main()
