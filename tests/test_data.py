from __future__ import annotations

import pandas as pd

from scanner.config import IST
from scanner.data import drop_open_bar, normalize_ticker, resample_calendar, resample_nse_intraday


def test_normalize_ticker():
    assert normalize_ticker("reliance") == "RELIANCE.NS"
    assert normalize_ticker("TCS.NS") == "TCS.NS"
    assert normalize_ticker("^NSEI") == "^NSEI"
    assert normalize_ticker("# comment") == ""
    assert normalize_ticker("nan") == ""


def test_drop_open_bar_weekly_and_monthly():
    # Wednesday 2026-12-23 10:00 IST -> week ending Fri 2026-12-25 is still open,
    # month ending Thu 2026-12-31 is still open.
    now_utc = pd.Timestamp("2026-12-23 10:00", tz=IST).tz_convert("UTC")

    wk = pd.DataFrame(
        {"Open": [1, 2], "High": [1, 2], "Low": [1, 2], "Close": [1, 2], "Volume": [10, 20]},
        index=pd.DatetimeIndex(["2026-12-18", "2026-12-25"], tz=IST),
    )
    out_wk = drop_open_bar(wk, "1W", now_utc=now_utc, allow_partial=False)
    assert len(out_wk) == 1
    assert out_wk.index[-1].strftime("%Y-%m-%d") == "2026-12-18"

    mo = pd.DataFrame(
        {"Open": [1, 2], "High": [1, 2], "Low": [1, 2], "Close": [1, 2], "Volume": [10, 20]},
        index=pd.DatetimeIndex(["2026-11-30", "2026-12-31"], tz=IST),
    )
    out_mo = drop_open_bar(mo, "1M", now_utc=now_utc, allow_partial=False)
    assert len(out_mo) == 1
    assert out_mo.index[-1].strftime("%Y-%m-%d") == "2026-11-30"

    # After month-end close (2026-12-31 15:40 IST) both bars are closed
    after_utc = pd.Timestamp("2026-12-31 15:40", tz=IST).tz_convert("UTC")
    assert len(drop_open_bar(wk, "1W", now_utc=after_utc, allow_partial=False)) == 2
    assert len(drop_open_bar(mo, "1M", now_utc=after_utc, allow_partial=False)) == 2


def test_resample_nse_intraday_drops_incomplete_bucket():
    idx = pd.DatetimeIndex(
        [
            "2026-12-22 09:15", "2026-12-22 10:15", "2026-12-22 11:15",
            "2026-12-22 12:15", "2026-12-22 13:15", "2026-12-22 14:15",
            "2026-12-23 09:15",
        ],
        tz=IST,
    )
    df = pd.DataFrame(
        {"Open": 100.0, "High": 105.0, "Low": 99.0, "Close": 102.0, "Volume": 1000.0},
        index=idx,
    )
    # At 10:47 IST on Dec 23, the Dec 23 [09:15-11:15) 2h bucket is NOT closed yet.
    now_utc = pd.Timestamp("2026-12-23 10:47", tz=IST).tz_convert("UTC")
    r2 = resample_nse_intraday(df, 2, now_utc=now_utc, allow_partial=False)
    assert len(r2) == 3  # Only Dec 22's three complete 2h buckets
    assert r2.index[-1].strftime("%Y-%m-%d") == "2026-12-22"

    r2_partial = resample_nse_intraday(df, 2, now_utc=now_utc, allow_partial=True)
    assert len(r2_partial) == 4


def test_resample_calendar_drops_open_week():
    idx = pd.date_range("2026-12-01", "2026-12-23", freq="B", tz=IST)
    df = pd.DataFrame(
        {"Open": 10.0, "High": 12.0, "Low": 9.0, "Close": 11.0, "Volume": 100.0},
        index=idx,
    )
    now_utc = pd.Timestamp("2026-12-23 12:00", tz=IST).tz_convert("UTC")
    w = resample_calendar(df, "W-FRI", now_utc=now_utc, allow_partial=False)
    assert w.index[-1].strftime("%Y-%m-%d") == "2026-12-18"
