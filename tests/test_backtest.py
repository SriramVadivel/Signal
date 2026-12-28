from __future__ import annotations

import pandas as pd
import pytest

from scanner import config
from scanner.backtest import backtest_signals, write_bt_summary


def _make_sig_df(rows: list[dict]) -> pd.DataFrame:
    idx = pd.date_range("2026-06-01", periods=len(rows), freq="B")
    defaults = {
        "Open": 100.0, "High": 100.0, "Low": 100.0, "Close": 100.0,
        "new_signal": "", "buy_score": 0.0, "sell_score": 0.0,
        "RSI": 50.0, "ADX": 25.0, "ATR": 2.0, "ST_dir": -1.0,
        "Momentum_state": "NONE", "ROC_state": "NONE", "MACD_state": "NONE",
        "TSI_state": "NONE", "RSI_state": "NONE", "Supertrend_state": "BUY",
        "EMA_state": "BUY", "ADX_state": "BUY",
    }
    data = [{**defaults, **r} for r in rows]
    return pd.DataFrame(data, index=idx)


def test_compounded_returns_and_m2m_drawdown(monkeypatch):
    monkeypatch.setattr(config, "COST_PCT", 0.0)
    monkeypatch.setattr(config, "SL_PCT", 0.0)
    monkeypatch.setattr(config, "TRAILING_SL_PCT", 0.0)
    monkeypatch.setattr(config, "SL_ATR_MULT", 0.0)
    monkeypatch.setattr(config, "SL_USE_SUPERTREND", False)
    monkeypatch.setattr(config, "SL_INTRABAR", False)
    monkeypatch.setattr(config, "MIN_HOLD_BARS", 0)
    monkeypatch.setattr(config, "COOLDOWN_BARS", 0)

    # Trade 1: +10%, dips to 90 (-10%) intra-trade before closing at 110
    # Trade 2: +10% -> compounded = 1.1 * 1.1 - 1 = +21.0% (NOT additive +20.0%)
    sig = _make_sig_df([
        {"Close": 100.0, "new_signal": "BUY", "buy_score": 4},
        {"Close": 90.0},
        {"Close": 110.0, "new_signal": "SELL", "sell_score": 3},
        {"Close": 100.0, "new_signal": "BUY", "buy_score": 4},
        {"Close": 110.0, "new_signal": "SELL", "sell_score": 3},
    ])
    summary, trades = backtest_signals(sig, "1D", months=6)
    assert summary[0] == 2  # trades
    assert summary[1] == 2  # wins
    assert summary[4] == pytest.approx(10.0, abs=0.01)  # M2M drawdown captured 100 -> 90!
    assert summary[5] == pytest.approx(21.0, abs=0.01)  # Compounded +21%, not additive +20%
    assert len(trades) == 2


def test_open_m2m_trade_applies_half_cost(monkeypatch):
    monkeypatch.setattr(config, "COST_PCT", 0.40)  # 0.40% round-trip => 0.20% entry half-cost
    monkeypatch.setattr(config, "SL_PCT", 0.0)
    monkeypatch.setattr(config, "SL_INTRABAR", False)

    sig = _make_sig_df([
        {"Close": 100.0, "new_signal": "BUY"},
        {"Close": 100.0},
    ])
    summary, trades = backtest_signals(sig, "1D", months=6)
    assert summary[6] == 1  # open_flag
    assert summary[5] == pytest.approx(-0.20, abs=0.01)
    assert trades[0][16] == "M2M"


def test_intrabar_gap_down_fills_at_open_and_records_config(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "COST_PCT", 0.0)
    monkeypatch.setattr(config, "SL_PCT", 5.0)  # stop at 95.0
    monkeypatch.setattr(config, "SL_INTRABAR", True)
    monkeypatch.setattr(config, "BT_SUMMARY_FILE", tmp_path / "bt_summary.json")

    sig = _make_sig_df([
        {"Open": 100.0, "High": 100.0, "Low": 100.0, "Close": 100.0, "new_signal": "BUY"},
        # Gaps down to 90.0 (below 95.0 stop), recovers to close at 98.0 -> MUST fill at Open 90.0
        {"Open": 90.0, "High": 99.0, "Low": 88.0, "Close": 98.0},
    ])
    summary, trades = backtest_signals(sig, "1D", months=6)
    assert trades[0][3] == pytest.approx(90.0, abs=0.01)
    assert trades[0][16] == "SL"
    # Max DD should reflect the 90.0 fill (10%), NOT the post-stop low of 88.0 (12%)
    assert summary[4] == pytest.approx(10.0, abs=0.01)

    write_bt_summary({"TEST.NS": {"1D": summary}})
    text = (tmp_path / "bt_summary.json").read_text(encoding="utf-8")
    assert '"sl_intrabar":true' in text
    assert '"dedupe_mom_roc":' in text
