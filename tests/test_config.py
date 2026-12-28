from __future__ import annotations

from scanner.config import resolve_alert_timeframe


def test_resolve_alert_timeframe_valid():
    assert resolve_alert_timeframe("1d") == "1D"
    assert resolve_alert_timeframe("30m") == "30m"
    assert resolve_alert_timeframe("60m") == "1h"
    assert resolve_alert_timeframe("1w") == "1W"
    assert resolve_alert_timeframe("1mo") == "1M"


def test_resolve_alert_timeframe_rejects_1m_ambiguity():
    # "1m" (1-minute) must NEVER silently map to "1M" (monthly)
    assert resolve_alert_timeframe("1m") == "1D"
    assert resolve_alert_timeframe("unknown_tf") == "1D"
