"""Signal summaries, compounded/M2M backtest engine, and bt_summary/bt_trades persistence."""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from . import config
from .data import safe_float
from .indicators import IND_STATE_IDX, SHORT_STATE, STATE_REASON

_STATE_COLS = [
    "Momentum_state", "ROC_state", "MACD_state", "TSI_state",
    "RSI_state", "Supertrend_state", "EMA_state", "ADX_state",
]


def sig_code(s: str) -> str:
    return "B" if s == "BUY" else "S" if s == "SELL" else "N"


def fmt_ts(ts: pd.Timestamp, tf_id: str) -> str:
    if tf_id in {"1D", "1W", "1M"}:
        return ts.strftime("%Y-%m-%d")
    if ts.tzinfo is not None:
        return ts.tz_convert(config.IST).strftime("%Y-%m-%d %H:%M")
    return ts.strftime("%Y-%m-%d %H:%M")


def _encode_state_matrix(sig: pd.DataFrame) -> np.ndarray:
    """Encode 8 indicator state columns to an (N, 8) integer numpy matrix once (no .iloc in loops)."""
    n = len(sig)
    mat = np.zeros((n, len(_STATE_COLS)), dtype=np.int16)
    for j, col in enumerate(_STATE_COLS):
        if col in sig.columns:
            mat[:, j] = sig[col].map(IND_STATE_IDX).fillna(0).to_numpy(dtype=np.int16)
    return mat


def compact_tf_summary(sig: pd.DataFrame, tf_id: str) -> dict[str, Any]:
    """Build compact per-timeframe snapshot including historical lookback signals."""
    last, prev = sig.iloc[-1], sig.iloc[-2]
    n_lookback = len(config.TF_MAP[tf_id]["lookbacks"])
    hist = []
    for k in range(n_lookback):
        pos = -1 - k
        if abs(pos) <= len(sig):
            row = sig.iloc[pos]
            hist.append([
                sig_code(str(row["signal"])),
                int(round(float(row["buy_score"]))),
                int(round(float(row["sell_score"]))),
                fmt_ts(sig.index[pos], tf_id),
            ])
        else:
            hist.append(["", 0, 0, ""])

    state_indices = [IND_STATE_IDX.get(str(last[col]), 0) for col in _STATE_COLS]
    prev_c = float(prev["Close"])
    last_c = float(last["Close"])
    chg = ((last_c / prev_c) - 1.0) * 100.0 if prev_c > 0 else 0.0

    return {
        "s": sig_code(str(last["signal"])),
        "ns": sig_code(str(last["new_signal"])) if last["new_signal"] else "",
        "bs": int(round(float(last["buy_score"]))),
        "ss": int(round(float(last["sell_score"]))),
        "bc": None if pd.isna(last["bars_since"]) else int(last["bars_since"]),
        "c": round(last_c, 2),
        "p": round(chg, 2),
        "ts": fmt_ts(sig.index[-1], tf_id),
        "h": hist,
        "i": state_indices,
        "rsi": safe_float(last["RSI"], 1),
        "adx": safe_float(last["ADX"], 1),
    }


def _round_opt(v: float, d: int = 1) -> float | None:
    return None if (v is None or math.isnan(v) or math.isinf(v)) else round(float(v), d)


def _intrabar_stop_fill(stop_px: float, open_px: float, close_px: float) -> float:
    """Realistic stop fill: if bar opens below stop (gap-down), fill at Open; else at stop."""
    if not math.isnan(open_px) and open_px > 0 and open_px < stop_px:
        return open_px
    return min(stop_px, close_px) if close_px > 0 else stop_px


def backtest_signals(
    sig: pd.DataFrame, tf_id: str, months: int | None = None
) -> tuple[list[Any], list[list[Any]]]:
    """
    Simulate long-only compounded portfolio over the last `months` months:
      - Enters on NEW BUY transition at bar close (when flat).
      - Exits on stop-loss / trailing-stop / ATR-stop / Supertrend-flip / NEW SELL.
      - Tracks mark-to-market intra-trade max drawdown on every bar while in a position.
      - Applies half round-trip COST_PCT on open M2M trades (entry fee/slippage).
      - Uses realistic gap-down Open fills and High-based trailing peak when SL_INTRABAR=1.

    Returns:
      (summary, trades)
      - summary: [trades, wins, gross_profit_pct, gross_loss_pct, max_dd_pct, net_pct, open_flag, avg_bars]
      - trades: compact trade records (17 elements each).
    """
    win_months = config.BACKTEST_MONTHS if months is None else months
    empty_summary = [0, 0, 0.0, 0.0, 0.0, 0.0, 0, 0.0]
    if sig.empty:
        return empty_summary, []

    if tf_id == "30m":
        window = sig
    else:
        cutoff = sig.index[-1] - pd.DateOffset(months=win_months)
        window = sig[sig.index >= cutoff]

    if len(window) < 2:
        return empty_summary, []

    closes = window["Close"].to_numpy(dtype=float)
    opens = window["Open"].to_numpy(dtype=float) if "Open" in window.columns else closes
    highs = window["High"].to_numpy(dtype=float) if "High" in window.columns else closes
    lows = window["Low"].to_numpy(dtype=float) if "Low" in window.columns else closes
    new_sigs = window["new_signal"].to_numpy()
    buy_scores = window["buy_score"].to_numpy(dtype=float)
    sell_scores = window["sell_score"].to_numpy(dtype=float)
    rsis = window["RSI"].to_numpy(dtype=float)
    adxs = window["ADX"].to_numpy(dtype=float)
    atrs = window["ATR"].to_numpy(dtype=float) if "ATR" in window.columns else np.zeros(len(window), dtype=float)
    st_dirs = window["ST_dir"].to_numpy(dtype=float) if "ST_dir" in window.columns else np.full(len(window), -1.0)
    state_mat = _encode_state_matrix(window)
    idxs = window.index

    sl_pct = config.SL_PCT
    tsl_pct = config.TRAILING_SL_PCT
    sl_atr_mult = config.SL_ATR_MULT
    sl_use_st = config.SL_USE_SUPERTREND
    sl_intrabar = config.SL_INTRABAR
    min_hold = config.MIN_HOLD_BARS
    cooldown_bars = config.COOLDOWN_BARS
    cost_pct = config.COST_PCT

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

    eq = 1.0
    eq_peak = 1.0
    max_dd = 0.0
    rets: list[float] = []
    bars_held: list[int] = []
    trades: list[list[Any]] = []

    def _update_dd(cur_eq: float) -> None:
        nonlocal eq_peak, max_dd
        if cur_eq > eq_peak:
            eq_peak = cur_eq
        if eq_peak > 0:
            dd = (eq_peak - cur_eq) / eq_peak * 100.0
            if dd > max_dd:
                max_dd = dd

    def _close_trade(i_bar: int, exit_px: float, reason: str, is_open: int) -> None:
        nonlocal eq
        held_b = i_bar - entry_bar
        out_bs = int(round(buy_scores[i_bar])) if not math.isnan(buy_scores[i_bar]) else 0
        out_ss = int(round(sell_scores[i_bar])) if not math.isnan(sell_scores[i_bar]) else 0
        gross_ret = (exit_px - entry_price) / entry_price
        if cost_pct > 0:
            cost_dec = (cost_pct / 200.0) if is_open else (cost_pct / 100.0)
        else:
            cost_dec = 0.0
        net_ret = gross_ret - cost_dec
        eq = max(0.0, eq * (1.0 + net_ret))
        _update_dd(eq)
        rets.append(net_ret)
        bars_held.append(held_b)
        trades.append([
            entry_ts,
            fmt_ts(idxs[i_bar], tf_id),
            round(entry_price, 2),
            round(float(exit_px), 2),
            entry_bs,
            entry_ss,
            out_bs,
            out_ss,
            held_b,
            is_open,
            entry_inds,
            state_mat[i_bar].tolist(),
            entry_rsi,
            _round_opt(rsis[i_bar], 1),
            entry_adx,
            _round_opt(adxs[i_bar], 1),
            reason,
        ])

    for i in range(len(window)):
        ns = new_sigs[i]
        price = closes[i]
        if math.isnan(price) or price <= 0:
            continue
        open_px = opens[i] if not math.isnan(opens[i]) else price
        high_px = highs[i] if not math.isnan(highs[i]) else price
        low_px = lows[i] if not math.isnan(lows[i]) else price

        if not in_pos:
            if ns == "BUY" and i >= cooldown_until:
                in_pos = True
                entry_price = price
                peak_price = price
                entry_bar = i
                entry_ts = fmt_ts(idxs[i], tf_id)
                entry_bs = int(round(buy_scores[i])) if not math.isnan(buy_scores[i]) else 0
                entry_ss = int(round(sell_scores[i])) if not math.isnan(sell_scores[i]) else 0
                entry_inds = state_mat[i].tolist()
                entry_rsi = _round_opt(rsis[i], 1)
                entry_adx = _round_opt(adxs[i], 1)
        else:
            # Update trailing peak (High when intrabar stops enabled, Close otherwise)
            peak_candidate = high_px if sl_intrabar else price
            if peak_candidate > peak_price:
                peak_price = peak_candidate

            held = i - entry_bar
            probe_px = low_px if sl_intrabar else price
            atr_val = float(atrs[i]) if not math.isnan(atrs[i]) else 0.0

            hit_sl = sl_pct > 0 and probe_px <= entry_price * (1.0 - sl_pct / 100.0)
            hit_tsl = tsl_pct > 0 and probe_px <= peak_price * (1.0 - tsl_pct / 100.0)
            hit_atr = sl_atr_mult > 0 and atr_val > 0 and probe_px <= (peak_price - sl_atr_mult * atr_val)
            st_flip = sl_use_st and not math.isnan(st_dirs[i]) and float(st_dirs[i]) > 0
            hit_sig = ns == "SELL" and held >= min_hold

            if hit_sl:
                stop_px = entry_price * (1.0 - sl_pct / 100.0)
                fill_px = _intrabar_stop_fill(stop_px, open_px, price) if sl_intrabar else price
                _close_trade(i, fill_px, "SL", 0)
                cooldown_until = i + cooldown_bars + 1 if cooldown_bars > 0 else -1
                in_pos = False
            elif hit_tsl:
                tstop_px = peak_price * (1.0 - tsl_pct / 100.0)
                fill_px = _intrabar_stop_fill(tstop_px, open_px, price) if sl_intrabar else price
                _close_trade(i, fill_px, "TSL", 0)
                cooldown_until = i + cooldown_bars + 1 if cooldown_bars > 0 else -1
                in_pos = False
            elif hit_atr:
                astop_px = peak_price - sl_atr_mult * atr_val
                fill_px = _intrabar_stop_fill(astop_px, open_px, price) if sl_intrabar else price
                _close_trade(i, fill_px, "ATR_SL", 0)
                cooldown_until = i + cooldown_bars + 1 if cooldown_bars > 0 else -1
                in_pos = False
            elif st_flip:
                _close_trade(i, price, "ST_SL", 0)
                cooldown_until = i + cooldown_bars + 1 if cooldown_bars > 0 else -1
                in_pos = False
            elif hit_sig:
                _close_trade(i, price, "SELL", 0)
                in_pos = False
            else:
                # Position stayed open through the bar: record M2M equity peak/trough
                trough_px = low_px if sl_intrabar else price
                m2m_high_px = high_px if sl_intrabar else price
                _update_dd(eq * (m2m_high_px / entry_price))
                _update_dd(eq * (trough_px / entry_price))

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
    net_compounded = (eq - 1.0) * 100.0
    max_dd = min(max_dd, 100.0)
    avg_bars = sum(bars_held) / n

    return [
        n,
        wins,
        round(gp, 2),
        round(gl, 2),
        round(max_dd, 2),
        round(net_compounded, 2),
        open_flag,
        round(avg_bars, 1),
    ], trades


def write_bt_trade_files(bt_trades_all: dict[str, dict[str, list[list[Any]]]]) -> tuple[int, float]:
    """Write one compact JSON file per ticker under BT_TRADES_DIR for lazy-loading."""
    config.BT_TRADES_DIR.mkdir(parents=True, exist_ok=True)
    expected = set()
    total_bytes = 0
    for ticker, tf_map in sorted(bt_trades_all.items()):
        fname = f"{ticker}.json"
        expected.add(fname)
        out_path = config.BT_TRADES_DIR / fname
        raw = json.dumps(tf_map, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
        out_path.write_text(raw, encoding="utf-8")
        total_bytes += len(raw.encode("utf-8"))

    for old_file in config.BT_TRADES_DIR.glob("*.json"):
        if old_file.name not in expected:
            try:
                old_file.unlink()
            except OSError:
                pass
    return len(expected), total_bytes / (1024 * 1024)


def write_bt_summary(
    backtest_map: dict[str, dict[str, list[Any]]],
    health: dict[str, Any] | None = None,
) -> float:
    """Write compact backtest summary (all tickers x timeframes) used by the dashboard."""
    now_ist = datetime.now(timezone.utc).astimezone(config.IST)
    doc: dict[str, Any] = {
        "updated_ist": now_ist.strftime("%Y-%m-%d %H:%M"),
        "months": config.BACKTEST_MONTHS,
        "min_buy_score": config.MIN_BUY_SCORE,
        "min_sell_score": config.MIN_SELL_SCORE,
        "include_early_buy": config.INCLUDE_EARLY_BUY,
        "include_early_sell": config.INCLUDE_EARLY_SELL,
        "dedupe_mom_roc": config.DEDUPE_MOM_ROC,
        "trend_filter_ema": config.TREND_FILTER_EMA,
        "cost_pct": config.COST_PCT,
        "sl_pct": config.SL_PCT,
        "trailing_sl_pct": config.TRAILING_SL_PCT,
        "sl_atr_mult": config.SL_ATR_MULT,
        "sl_use_supertrend": config.SL_USE_SUPERTREND,
        "sl_intrabar": config.SL_INTRABAR,
        "min_hold_bars": config.MIN_HOLD_BARS,
        "cooldown_bars": config.COOLDOWN_BARS,
        "backtest": backtest_map,
    }
    if health is not None:
        doc["health"] = health
    raw = json.dumps(doc, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    config.BT_SUMMARY_FILE.write_text(raw, encoding="utf-8")
    return len(raw.encode("utf-8")) / 1024


def load_bt_summary() -> dict[str, Any]:
    try:
        return json.loads(config.BT_SUMMARY_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load_bt_trade_files() -> dict[str, Any]:
    """Read bt_trades/*.json back (only needed when EMBED_BT_TRADES=1 in scan mode)."""
    out: dict[str, Any] = {}
    if config.BT_TRADES_DIR.exists():
        for fp in config.BT_TRADES_DIR.glob("*.json"):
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
