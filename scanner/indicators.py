"""Pine-compatible technical indicators, state machine, and signal scoring engine."""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import config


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
    direction = np.ones(n, dtype=float)
    prev_dir = 1
    for i in range(n):
        ub = hl2[i] + factor * atr[i]
        lb = hl2[i] - factor * atr[i]
        prev_lb = 0.0 if i == 0 or np.isnan(lb_f[i - 1]) else lb_f[i - 1]
        prev_ub = 0.0 if i == 0 or np.isnan(ub_f[i - 1]) else ub_f[i - 1]
        prev_close = close[i - 1] if i > 0 else np.nan
        lb_f[i] = lb if (lb > prev_lb or prev_close < prev_lb) else prev_lb
        ub_f[i] = ub if (ub < prev_ub or prev_close > prev_ub) else prev_ub
        if i == 0 or np.isnan(atr[i - 1]):
            cur_dir = 1
        elif prev_dir == 1:
            cur_dir = -1 if close[i] > ub_f[i] else 1
        else:
            cur_dir = 1 if close[i] < lb_f[i] else -1
        direction[i] = cur_dir
        prev_dir = cur_dir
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

IND_NAMES = ["Momentum", "ROC", "MACD", "TSI", "RSI", "Supertrend", "EMA50/200", "ADX"]
IND_STATES = [
    "NONE", "CROSS_BUY", "EXPAND_BUY", "EARLY_BUY", "WEAK_BUY",
    "CROSS_SELL", "EXPAND_SELL", "EARLY_SELL", "WEAK_SELL", "BUY", "SELL",
]
IND_STATE_IDX = {k: i for i, k in enumerate(IND_STATES)}
IND_LABELS = [SHORT_STATE.get(k, k) for k in IND_STATES]
IND_REASONS = [STATE_REASON.get(k, "") for k in IND_STATES]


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


def buy_pts(state: pd.Series, include_early: bool | None = None) -> pd.Series:
    use_early = config.INCLUDE_EARLY_BUY if include_early is None else include_early
    ok = ["CROSS_BUY", "EXPAND_BUY"] + (["EARLY_BUY"] if use_early else [])
    return state.isin(ok).astype(float)


def sell_pts(state: pd.Series, include_early: bool | None = None) -> pd.Series:
    use_early = config.INCLUDE_EARLY_SELL if include_early is None else include_early
    ok = ["CROSS_SELL", "EXPAND_SELL"] + (["EARLY_SELL"] if use_early else [])
    return state.isin(ok).astype(float)


def compute_signals(df: pd.DataFrame) -> pd.DataFrame:
    """Compute Pine-compatible indicator states, scores, and BUY/SELL transitions."""
    c = df["Close"]
    out = pd.DataFrame(index=df.index)
    out["Open"] = df["Open"] if "Open" in df.columns else c
    out["High"] = df["High"] if "High" in df.columns else c
    out["Low"] = df["Low"] if "Low" in df.columns else c
    out["Close"] = c

    mom = c.diff(10)
    states = {"Momentum": indicator_state(mom, sma(mom, 10))}
    roc = 100 * (c - c.shift(9)) / c.shift(9).replace(0, np.nan)
    states["ROC"] = indicator_state(roc, sma(roc, 10))
    macd = ema(c, 12) - ema(c, 26)
    macd_sig = ema(macd, 9)
    states["MACD"] = indicator_state(macd, macd_sig)
    out["MACD_hist"] = macd - macd_sig
    pc = c.diff()
    num = ema(ema(pc, 25), 13)
    den = ema(ema(pc.abs(), 25), 13)
    tsi = pd.Series(np.where(den.fillna(0) != 0, 100 * num / den, 0.0), index=c.index)
    states["TSI"] = indicator_state(tsi, ema(tsi, 13))
    rsi = pine_rsi(c, 14)
    states["RSI"] = indicator_state(rsi, ema(rsi, 14))
    out["RSI"] = rsi

    for k, v in states.items():
        out[f"{k}_state"] = v

    st_dir = pine_supertrend(df, config.ST_FACTOR, config.ST_ATR_PERIOD)
    st_buy, st_sell = st_dir < 0, st_dir > 0
    ema_f, ema_s = ema(c, config.EMA_FAST), ema(c, config.EMA_SLOW)
    ema_buy = (c > ema_f) & (ema_f > ema_s)
    ema_sell = (c < ema_f) & (ema_f < ema_s)
    di_p, di_m, adx = pine_dmi(df, config.ADX_LEN, config.ADX_LEN)
    adx_buy = (adx >= config.ADX_MIN) & (di_p > di_m)
    adx_sell = (adx >= config.ADX_MIN) & (di_m > di_p)

    out["Supertrend_state"] = np.where(st_buy, "BUY", np.where(st_sell, "SELL", "NONE"))
    out["EMA_state"] = np.where(ema_buy, "BUY", np.where(ema_sell, "SELL", "NONE"))
    out["ADX_state"] = np.where(adx_buy, "BUY", np.where(adx_sell, "SELL", "NONE"))
    out["ADX"] = adx
    out["ATR"] = rma(true_range(df, handle_na=True), 14)
    out["ST_dir"] = st_dir

    if config.DEDUPE_MOM_ROC:
        mom_roc_buy = np.maximum(buy_pts(states["Momentum"]), buy_pts(states["ROC"]))
        mom_roc_sell = np.maximum(sell_pts(states["Momentum"]), sell_pts(states["ROC"]))
        base_buy = mom_roc_buy + buy_pts(states["MACD"]) + buy_pts(states["TSI"]) + buy_pts(states["RSI"])
        base_sell = mom_roc_sell + sell_pts(states["MACD"]) + sell_pts(states["TSI"]) + sell_pts(states["RSI"])
    else:
        base_buy = sum(buy_pts(s) for s in states.values())
        base_sell = sum(sell_pts(s) for s in states.values())

    raw_buy = base_buy + st_buy.astype(float) + ema_buy.astype(float) + adx_buy.astype(float)
    raw_sell = base_sell + st_sell.astype(float) + ema_sell.astype(float) + adx_sell.astype(float)
    buy_score = raw_buy.clip(upper=config.SCORE_CAP)
    sell_score = raw_sell.clip(upper=config.SCORE_CAP)

    is_buy = (buy_score >= config.MIN_BUY_SCORE) & (buy_score > sell_score)
    if config.TREND_FILTER_EMA:
        is_buy = is_buy & (c > ema_s)
    is_sell = (sell_score >= config.MIN_SELL_SCORE) & (sell_score > buy_score)
    new_buy = is_buy & ~is_buy.shift(1, fill_value=False)
    new_sell = is_sell & ~is_sell.shift(1, fill_value=False)

    pos = pd.Series(np.arange(len(df)), index=df.index)
    last_sig_pos = pos.where(new_buy | new_sell).ffill()

    out["buy_score"], out["sell_score"] = buy_score, sell_score
    out["signal"] = np.where(is_buy, "BUY", np.where(is_sell, "SELL", "NONE"))
    out["new_signal"] = np.where(new_buy, "BUY", np.where(new_sell, "SELL", ""))
    out["bars_since"] = pos - last_sig_pos
    return out
