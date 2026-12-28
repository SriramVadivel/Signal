"""CLI orchestrator for Signal scanner, backtester, and dashboard generator."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from . import config
from .backtest import (
    backtest_signals,
    compact_tf_summary,
    load_bt_summary,
    load_bt_trade_files,
    summarize_for_telegram,
    write_bt_summary,
    write_bt_trade_files,
)
from .data import (
    fetch_interval_cached,
    load_nse_holidays,
    load_universe,
    read_tickers,
    resample_calendar,
    resample_nse_intraday,
)
from .indicators import IND_LABELS, IND_NAMES, IND_REASONS, compute_signals
from .metals import fetch_metals_data
from .notify import finalize_health, notify, notify_health_errors
from .render import build_html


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

        for tdef in config.TIMEFRAMES:
            tf_id = tdef["id"]
            df = tf_frames.get(tf_id, {}).get(t)
            if df is None or len(df) < tdef["min_bars"]:
                continue
            try:
                sig = compute_signals(df)
                got_any = True
                if config.DO_SCAN:
                    tf_summary[tf_id] = compact_tf_summary(sig, tf_id)
                    if tf_id == config.ALERT_TIMEFRAME:
                        alert_results.append(summarize_for_telegram(t, sig))
                if config.DO_BACKTEST:
                    bt_sum, bt_tr = backtest_signals(sig, tf_id, months=config.BACKTEST_MONTHS)
                    bt_per_tf[tf_id] = bt_sum
                    if bt_tr:
                        bt_trades_per_tf[tf_id] = bt_tr
            except Exception as exc:
                config.log.warning("%s [%s]: signal/backtest failed: %s", t, tf_id, exc)

        if not got_any:
            if t not in failed:
                failed.append(t)
            continue

        if config.DO_BACKTEST:
            if bt_per_tf:
                backtest_map[t] = bt_per_tf
            if bt_trades_per_tf:
                bt_trades_all[t] = bt_trades_per_tf
        if not config.DO_SCAN:
            continue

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
    now_ist = now_utc.astimezone(config.IST)
    payload = {
        "meta": {
            "updated_utc": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
            "updated_ist": now_ist.strftime("%Y-%m-%d %H:%M"),
            "alert_tf": config.ALERT_TIMEFRAME,
            "total_universe": len(universe_rows),
            "total_scanned": len(screener_rows),
            "failed": sorted(set(failed)),
            "min_buy": config.MIN_BUY_SCORE,
            "min_sell": config.MIN_SELL_SCORE,
            "include_early_buy": config.INCLUDE_EARLY_BUY,
            "include_early_sell": config.INCLUDE_EARLY_SELL,
            "dedupe_mom_roc": config.DEDUPE_MOM_ROC,
            "trend_filter_ema": config.TREND_FILTER_EMA,
            "score_cap": config.SCORE_CAP,
            "default_alloc": config.DEFAULT_ALLOC,
            "run_mode": config.RUN_MODE,
            "bt_summary_file": config.BT_SUMMARY_FILE.name,
            "timeframes": [
                {
                    "id": t["id"],
                    "label": t["label"],
                    "lookbacks": t["lookbacks"],
                    "bt_window": t["bt_window"],
                    "note": t["note"],
                }
                for t in config.TIMEFRAMES
            ],
            "ind_names": IND_NAMES,
            "ind_labels": IND_LABELS,
            "ind_reasons": IND_REASONS,
            "bt_trades_dir": "" if config.EMBED_BT_TRADES else config.BT_TRADES_DIR.name,
            "bt_trades_embedded": config.EMBED_BT_TRADES,
            "holidays": load_nse_holidays(),
            "alert_rule": config.ALERT_RULE,
            "cost_pct": config.COST_PCT,
            "sl_atr_mult": config.SL_ATR_MULT,
            "sl_use_supertrend": config.SL_USE_SUPERTREND,
            "sl_intrabar": config.SL_INTRABAR,
        },
        "screener": screener_rows,
        "backtest": backtest_map,
        "universe": universe_rows,
    }
    if config.EMBED_BT_TRADES:
        payload["backtest_trades"] = bt_trades_all
    return payload, alert_results, bt_trades_all


def main() -> None:
    t0 = time.time()
    config.reset_health()

    if config.SKIP_HOLIDAY and config.RUN_MODE == "scan":
        today_ist = datetime.now(timezone.utc).astimezone(config.IST).strftime("%Y-%m-%d")
        hols = load_nse_holidays()
        if today_ist in hols:
            config.log.info("NSE market holiday (%s — %s) — skipping scan", today_ist, hols[today_ist])
            return

    universe_rows, universe_lookup = load_universe()
    tickers = read_tickers()
    config.log.info(
        "RUN_MODE=%s | loaded %d tickers (universe=%d) | alert_tf=%s | batch_size=%d",
        config.RUN_MODE, len(tickers), len(universe_rows), config.ALERT_TIMEFRAME, config.BATCH_SIZE,
    )

    if not tickers:
        config.log.error("No tickers found — aborting")
        return

    raw_30m = fetch_interval_cached(tickers, "30m", config.PERIOD_30M, min_bars=config.TF_MAP["30m"]["min_bars"])
    raw_1h = fetch_interval_cached(tickers, "1h", config.PERIOD_1H, min_bars=config.TF_MAP["1h"]["min_bars"])
    raw_1d = fetch_interval_cached(tickers, "1d", config.PERIOD_1D, min_bars=config.TF_MAP["1D"]["min_bars"])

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
            if len(d2) >= config.TF_MAP["2h"]["min_bars"]:
                tf_frames["2h"][t] = d2
            d4 = resample_nse_intraday(df1h, 4)
            if len(d4) >= config.TF_MAP["4h"]["min_bars"]:
                tf_frames["4h"][t] = d4
        except Exception as exc:
            config.log.warning("%s: intraday resample failed: %s", t, exc)

    for t, df1d in raw_1d.items():
        try:
            dw = resample_calendar(df1d, "W-FRI")
            if len(dw) >= config.TF_MAP["1W"]["min_bars"]:
                tf_frames["1W"][t] = dw
            dm = resample_calendar(df1d, "ME")
            if len(dm) >= config.TF_MAP["1M"]["min_bars"]:
                tf_frames["1M"][t] = dm
        except Exception as exc:
            config.log.warning("%s: calendar resample failed: %s", t, exc)

    any_data = set().union(*[set(v.keys()) for v in tf_frames.values()])
    failed = [t for t in tickers if t not in any_data]

    payload, alert_results, bt_trades_all = build_payload(tickers, universe_rows, universe_lookup, tf_frames, failed)
    health = finalize_health(tickers, tf_frames, payload["meta"]["failed"], time.time() - t0)
    payload["meta"]["health"] = health
    notify_health_errors(health)

    if config.DO_BACKTEST:
        kb = write_bt_summary(payload["backtest"], health=health)
        config.log.info("Wrote %s (%.1f KB, %d tickers)", config.BT_SUMMARY_FILE, kb, len(payload["backtest"]))
        if not config.EMBED_BT_TRADES:
            n_files, mb = write_bt_trade_files(bt_trades_all)
            config.log.info("Wrote %d per-ticker backtest trade files to %s (%.2f MB total)", n_files, config.BT_TRADES_DIR, mb)

    if config.RUN_MODE == "backtest":
        config.log.info("Backtest run finished in %.1fs | health=%s (%d issues)", time.time() - t0, health["status"], len(health["issues"]))
        return

    notify(alert_results, screener_rows=payload["screener"], bt_map=payload["backtest"])

    if config.RUN_MODE == "scan" and config.EMBED_BT_TRADES:
        stored = load_bt_summary()
        payload["backtest"] = stored.get("backtest", {})
        payload["backtest_trades"] = load_bt_trade_files()
        payload["meta"]["bt_updated"] = stored.get("updated_ist", "")
    elif config.RUN_MODE == "full":
        payload["meta"]["bt_updated"] = payload["meta"]["updated_ist"]

    metals = fetch_metals_data()
    if metals:
        payload["metals"] = metals

    config.OUTPUT_HTML.write_text(build_html(payload), encoding="utf-8")
    elapsed = time.time() - t0
    size_kb = config.OUTPUT_HTML.stat().st_size / 1024
    config.log.info(
        "Wrote %s (%.1f KB) | %d ok, %d failed | %.1fs",
        config.OUTPUT_HTML, size_kb, len(payload["screener"]), len(payload["meta"]["failed"]), elapsed,
    )
