from __future__ import annotations

import numpy as np
import pandas as pd

from scanner import config
from scanner.indicators import compute_signals, pine_rsi, pine_supertrend


def _synthetic_ohlcv(n: int = 260, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    steps = rng.normal(0.001, 0.015, size=n)
    close = 100.0 * np.exp(np.cumsum(steps))
    open_ = close * (1 + rng.normal(0, 0.003, size=n))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.005, size=n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.005, size=n)))
    vol = rng.integers(10_000, 100_000, size=n).astype(float)
    idx = pd.date_range("2025-01-01", periods=n, freq="B")
    return pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close, "Volume": vol}, index=idx)


def test_pine_rsi_bounds():
    df = _synthetic_ohlcv(100)
    rsi = pine_rsi(df["Close"], 14).dropna()
    assert len(rsi) > 50
    assert (rsi >= 0).all() and (rsi <= 100).all()


def test_pine_supertrend_direction_values():
    df = _synthetic_ohlcv(100)
    st = pine_supertrend(df, 3.0, 10)
    assert set(st.unique()).issubset({-1.0, 1.0})


def test_compute_signals_dedupe_and_trend_filter(monkeypatch):
    df = _synthetic_ohlcv(260)
    monkeypatch.setattr(config, "DEDUPE_MOM_ROC", False)
    monkeypatch.setattr(config, "TREND_FILTER_EMA", False)
    base = compute_signals(df)
    assert {"buy_score", "sell_score", "signal", "new_signal", "Open", "High", "Low", "Close"}.issubset(base.columns)
    assert (base["buy_score"] <= config.SCORE_CAP).all()

    monkeypatch.setattr(config, "DEDUPE_MOM_ROC", True)
    deduped = compute_signals(df)
    # Deduplicating Mom & ROC can only reduce or keep raw buy scores equal
    assert (deduped["buy_score"] <= base["buy_score"]).all()

    monkeypatch.setattr(config, "TREND_FILTER_EMA", True)
    filtered = compute_signals(df)
    ema200 = df["Close"].ewm(span=200, adjust=False).mean()
    buys = filtered[filtered["signal"] == "BUY"]
    assert (buys["Close"] > ema200.loc[buys.index]).all()
