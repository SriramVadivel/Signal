"""Telegram notifications (de-duplicated) and structured run-health telemetry."""
from __future__ import annotations

import html
import json
import time
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import requests

from . import config
from .backtest import fmt_ts, load_bt_summary
from .data import load_watchlist


def load_state() -> dict[str, str]:
    try:
        return json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict[str, str]) -> None:
    config.STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def send_telegram(text: str) -> bool:
    if not (config.TELEGRAM_TOKEN and config.TELEGRAM_CHAT_ID):
        config.log.warning("Telegram credentials missing - skipping notification")
        return False
    url = f"https://api.telegram.org/bot{config.TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(text), 4000):
        try:
            r = requests.post(
                url,
                data={"chat_id": config.TELEGRAM_CHAT_ID, "text": text[i: i + 4000], "parse_mode": "HTML"},
                timeout=15,
            )
            r.raise_for_status()
        except requests.RequestException as exc:
            config.log.error("Telegram send failed: %s", exc)
            return False
    return True


def notify(
    results: list[dict[str, Any]],
    screener_rows: list[dict[str, Any]] | None = None,
    bt_map: dict[str, Any] | None = None,
) -> None:
    if not results:
        return
    state = load_state()
    watchlist = load_watchlist() if config.ALERT_RULE == "watchlist" else set()
    scr_by_tk = {r["t"]: r for r in (screener_rows or [])}
    bt_source = bt_map or load_bt_summary().get("backtest", {})

    def _passes_rule(tk: str, sig: str) -> str | None:
        if config.ALERT_RULE == "watchlist":
            return "Watchlist" if tk in watchlist else None
        if config.ALERT_RULE == "confluence":
            row = scr_by_tk.get(tk, {})
            tfs = row.get("tf", {})
            target = "B" if sig == "BUY" else "S"
            aligned = sum(1 for v in tfs.values() if isinstance(v, dict) and v.get("s") == target)
            return f"Confluence {aligned}/{len(tfs)}" if aligned >= config.ALERT_MIN_CONFLUENCE else None
        if config.ALERT_RULE == "best_tf":
            m = bt_source.get(tk, {})
            best_tf, best_net = None, -1e9
            for tf_id, arr in m.items():
                if isinstance(arr, list) and len(arr) >= 6 and arr[0] > 0 and arr[5] > best_net:
                    best_tf, best_net = tf_id, arr[5]
            return f"Best TF ({best_tf}, {best_net:+.1f}%)" if best_tf == config.ALERT_TIMEFRAME else None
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
        key = f"{r['ticker']}|{config.ALERT_TIMEFRAME}|{sig}"
        if state.get(key) == r["bar_ts"]:
            continue
        icon = "🟢" if sig == "BUY" else "🔴"
        detail = ", ".join(f"{i['name']}: {i['label']}" for i in r["inds"])
        rule_line = f" | {html.escape(reason_tag)}" if reason_tag else ""
        blocks.append(
            f"{icon} <b>{html.escape(r['ticker'])}</b> [{config.ALERT_TIMEFRAME}] {sig} @ {r['close']:.2f}{rule_line}\n"
            f"Score BUY {r['buy_score']:.0f} | SELL {r['sell_score']:.0f} ({html.escape(r['bar_ts'])})\n"
            f"<i>{html.escape(detail)}</i>"
        )
        sent_keys[key] = r["bar_ts"]
    if not blocks:
        config.log.info("No new %s BUY/SELL signals matching ALERT_RULE=%s for Telegram", config.ALERT_TIMEFRAME, config.ALERT_RULE)
        return
    if send_telegram(f"📈 <b>Signal alerts ({config.ALERT_TIMEFRAME} · {config.ALERT_RULE})</b>\n\n" + "\n\n".join(blocks)):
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
    now_ist = now_utc.astimezone(config.IST)
    market_open = config.is_nse_market_open(now_ist)
    total = len(tickers)

    config.HEALTH["elapsed_s"] = round(elapsed_s, 1)
    config.HEALTH["market_open"] = market_open
    config.HEALTH["checked_ist"] = now_ist.strftime("%Y-%m-%d %H:%M")
    config.HEALTH["run_mode"] = config.RUN_MODE

    for iv, st in config.HEALTH["fetch"].items():
        cf = int(st.get("chunks_failed") or 0)
        ct = int(st.get("chunks_total") or 0)
        if cf > 0:
            config.add_issue(
                "error",
                f"FETCH_CHUNK_{iv.upper()}",
                f"{iv}: {cf}/{ct} download chunk(s) failed",
                "; ".join(st.get("error_samples") or ["Yahoo Finance returned empty/error after retries"]),
                "Check GitHub Actions logs for Yahoo rate limits (429) or network errors; re-run with full_refresh=true or lower BATCH_SIZE (e.g. 25).",
            )
        if st.get("cache_fallback"):
            sev = "error" if market_open else "info"
            config.add_issue(
                sev,
                f"CACHE_FALLBACK_{iv.upper()}",
                f"{iv}: Yahoo returned 0 new bars — using cached history",
                "Market is open yet Yahoo Finance returned empty bars." if market_open else "Expected outside NSE trading hours / holiday.",
                "If market is open, check Yahoo Finance status or re-run workflow with full_refresh=true." if market_open else "No action needed on holidays/weekends.",
            )

    if failed:
        ratio = len(failed) / max(1, total)
        sev = "error" if ratio >= 0.10 else "warn"
        config.add_issue(
            sev,
            "MISSING_TICKERS",
            f"{len(failed)}/{total} ticker(s) returned no usable data",
            "Missing across all timeframes: " + ", ".join(failed[:12]) + ("…" if len(failed) > 12 else ""),
            "Verify symbol on Yahoo Finance (delisted/renamed/SME?) or remove invalid symbols from universe.csv / build_universe.py.",
            tickers=sorted(failed),
        )

    for tdef in config.TIMEFRAMES:
        tf_id = tdef["id"]
        frames = tf_frames.get(tf_id, {})
        ok_n = len(frames)
        if not frames:
            config.HEALTH["tf_stats"][tf_id] = {"ok": 0, "expected": total, "latest_bar": "", "stale_count": 0}
            config.add_issue(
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
            ts_str = fmt_ts(df.index[-1], tf_id)
            ticker_bars[t] = ts_str
            bar_counts[ts_str] = bar_counts.get(ts_str, 0) + 1
        cohort_bar = max(bar_counts.items(), key=lambda kv: kv[1])[0]
        stale_tks = sorted([t for t, ts in ticker_bars.items() if ts < cohort_bar])
        if tf_id == "1M":
            stale_tks = [t for t in stale_tks if ticker_bars[t][:7] < cohort_bar[:7]]

        config.HEALTH["tf_stats"][tf_id] = {
            "ok": ok_n,
            "expected": total,
            "latest_bar": cohort_bar,
            "stale_count": len(stale_tks),
            "stale_sample": stale_tks[:10],
        }
        if stale_tks and tf_id in {"30m", "1h", "2h", "4h", "1D"}:
            sev = "warn" if len(stale_tks) < max(5, int(0.05 * total)) else "error"
            config.add_issue(
                sev,
                f"STALE_{tf_id}",
                f"{tf_id}: {len(stale_tks)} ticker(s) lagging behind {cohort_bar}",
                f"Sample lagging tickers: {', '.join(stale_tks[:10])}" + ("…" if len(stale_tks) > 10 else ""),
                "Often caused by trading halt, illiquid session, or Yahoo lag. Re-run with full_refresh=true if persistent.",
                tickers=stale_tks,
            )

    return dict(config.HEALTH)


def notify_health_errors(health: dict[str, Any]) -> None:
    """Send a throttled Telegram ops alert when RUN_MODE hits critical fetch/data errors."""
    errs = [i for i in health.get("issues", []) if i.get("severity") == "error"]
    if not errs or not (config.TELEGRAM_TOKEN and config.TELEGRAM_CHAT_ID):
        return
    state = load_state()
    now_ts = time.time()
    fp = "|".join(sorted(i["code"] for i in errs))
    state_key = f"__HEALTH_ERR__|{config.RUN_MODE}|{fp}"
    last_sent = float(state.get(state_key, "0") or 0)
    if (now_ts - last_sent) < config.ERROR_ALERT_COOLDOWN_MIN * 60:
        config.log.info("Skipping duplicate health error Telegram alert (cooldown active)")
        return
    lines = [
        f"⚠️ <b>Signal Data Health Alert ({html.escape(config.RUN_MODE.upper())})</b>",
        f"Checked: {html.escape(str(health.get('checked_ist', '')))} IST | Elapsed: {health.get('elapsed_s', 0)}s",
        "",
    ]
    for e in errs[:6]:
        lines.append(f"• <b>{html.escape(e['title'])}</b>\n  {html.escape(e['detail'])}\n  <i>Fix: {html.escape(e['fix'])}</i>")
    if send_telegram("\n".join(lines)):
        state[state_key] = str(int(now_ts))
        save_state(state)
