"""
Build Tickers.txt = NIFTY 500 universe (Large / Mid / Small) ranked by fundamentals.

  Large = NIFTY 100            (100 stocks)
  Mid   = NIFTY Midcap 150     (150 stocks)
  Small = NIFTY Smallcap 250   (250 stocks)   -> 500 total (= NIFTY 500)

Constituents come from NSE's official index CSVs (always current); fundamentals from yfinance.
Each stock gets a 0-100 quality score = weighted percentile rank *within its own cap bucket*.

Env: TOP_PER_BUCKET=0 (all) | e.g. 50 -> only top 50 per bucket go to Tickers.txt
Outputs: Tickers.txt, universe.csv (all 500 with metrics + score)
"""
from __future__ import annotations

import io
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yfinance as yf

BASE = Path(__file__).parent
TOP_PER_BUCKET = int(os.getenv("TOP_PER_BUCKET", "0") or 0)
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

LISTS = {
    "LARGE": "ind_nifty100list.csv",
    "MID": "ind_niftymidcap150list.csv",
    "SMALL": "ind_niftysmallcap250list.csv",
}
BASE_URLS = ["https://www.niftyindices.com/IndexConstituent/",
             "https://archives.nseindia.com/content/indices/"]

# metric -> (weight, higher_is_better)
METRICS = {
    "roe": (0.25, True),
    "op_margin": (0.15, True),
    "rev_growth": (0.15, True),
    "earn_growth": (0.15, True),
    "debt_equity": (0.15, False),
    "pe": (0.15, False),
}
FINANCIAL_SKIP = {"debt_equity", "op_margin"}  # not meaningful for banks / NBFCs / insurers

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("universe")


def get_constituents(bucket: str, fname: str) -> pd.DataFrame:
    for base in BASE_URLS:
        try:
            r = requests.get(base + fname, headers=HEADERS, timeout=30)
            r.raise_for_status()
            df = pd.read_csv(io.StringIO(r.text))
            df.columns = [c.strip() for c in df.columns]
            df = df.rename(columns={"Company Name": "name", "Industry": "industry", "Symbol": "symbol"})
            df["bucket"] = bucket
            df["ticker"] = df["symbol"].astype(str).str.strip() + ".NS"
            return df[["ticker", "name", "industry", "bucket"]]
        except Exception as exc:  # try next mirror
            log.warning("%s from %s failed: %s", fname, base, exc)
    raise RuntimeError(f"Could not download {fname}")


def fetch_fundamentals(ticker: str, retries: int = 3) -> dict:
    for attempt in range(retries):
        try:
            info = yf.Ticker(ticker).info or {}
            if info.get("marketCap") or info.get("returnOnEquity") is not None:
                de = info.get("debtToEquity")  # Yahoo reports this in %
                return {
                    "ticker": ticker,
                    "mcap_cr": (info.get("marketCap") or np.nan) / 1e7,
                    "roe": info.get("returnOnEquity"),
                    "op_margin": info.get("operatingMargins"),
                    "rev_growth": info.get("revenueGrowth"),
                    "earn_growth": info.get("earningsGrowth"),
                    "debt_equity": de / 100 if de is not None else np.nan,
                    "pe": info.get("trailingPE"),
                }
        except Exception as exc:
            log.debug("%s attempt %d: %s", ticker, attempt + 1, exc)
        time.sleep(1.5 * (attempt + 1))
    return {"ticker": ticker}


def score(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for m in METRICS:
        df[m] = pd.to_numeric(df[m] if m in df else np.nan, errors="coerce")
    df.loc[df["pe"] <= 0, "pe"] = np.nan             # loss-making: PE meaningless
    df.loc[df["debt_equity"] < 0, "debt_equity"] = np.nan
    fin = df["industry"].fillna("").str.contains("Financial", case=False)
    for m in FINANCIAL_SKIP:
        df.loc[fin, m] = np.nan

    pct = pd.DataFrame(index=df.index)
    for m, (_, higher) in METRICS.items():
        pct[m] = df.groupby("bucket")[m].rank(pct=True, ascending=higher)
    w = pd.Series({m: v[0] for m, v in METRICS.items()})
    avail = pct.notna()
    df["metrics_used"] = avail.sum(axis=1)
    df["score"] = (pct.fillna(0) * w).sum(axis=1) / (avail * w).sum(axis=1).replace(0, np.nan) * 100
    df.loc[df["metrics_used"] < 3, "score"] = np.nan  # too little data to rank
    df["passes_gate"] = (df["roe"] > 0.10) & (df["debt_equity"].isna() | (df["debt_equity"] < 1.5))
    return df.sort_values(["bucket", "score"], ascending=[True, False])


def main() -> None:
    uni = pd.concat([get_constituents(b, f) for b, f in LISTS.items()], ignore_index=True)
    uni = uni.drop_duplicates("ticker")
    log.info("Universe: %s", uni["bucket"].value_counts().to_dict())

    with ThreadPoolExecutor(max_workers=8) as ex:
        fund = list(ex.map(fetch_fundamentals, uni["ticker"]))
    df = score(uni.merge(pd.DataFrame(fund), on="ticker", how="left"))
    df.round(4).to_csv(BASE / "universe.csv", index=False)

    lines = ["# Auto-generated by build_universe.py (NIFTY 500 ranked by fundamental score)"]
    for bucket in ["LARGE", "MID", "SMALL"]:
        sub = df[df["bucket"] == bucket].sort_values("score", ascending=False, na_position="last")
        if TOP_PER_BUCKET:
            sub = sub.head(TOP_PER_BUCKET)
        lines.append(f"\n# {bucket} CAP ({len(sub)})")
        lines += sub["ticker"].tolist()
    (BASE / "Tickers.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("Wrote Tickers.txt and universe.csv (%d rows, %d scored)", len(df), df["score"].notna().sum())


if __name__ == "__main__":
    main()
