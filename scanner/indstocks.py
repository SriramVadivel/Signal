"""Official INDstocks (INDmoney) REST API client for live data and order execution.

Implements verified endpoints from https://api-docs.indstocks.com/:
- Auth / Account: GET /user/profile, GET /funds, POST https://api.indmoney.com/generate/token
- Instruments:    GET /market/instruments?source=equity|fno|index|mcx (cached CSV)
- Market Data:    GET /market/quotes/full|ltp|mkt, GET /market/historical/{interval}
- Portfolio:      GET /portfolio/holdings, GET /portfolio/positions
- Orders/Margin:  GET /margin, GET /order-book, GET /trade-book,
                  POST /order, POST /order/modify, POST /order/cancel

Safety notes:
- Authorization header uses raw access_token (no "Bearer " prefix).
- Access tokens expire daily at 07:00 IST.
- Static IP whitelisting is required for live order placement/modify/cancel
  (NSE Circular NSE/INVG/67858). Read-only endpoints do not require it.
- Never blindly retry HTTP 512 on order placement if data.order_id is returned.
"""
from __future__ import annotations

import csv
import io
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

BASE_URL = "https://api.indstocks.com"
TOKEN_URL = "https://api.indmoney.com/generate/token"
CACHE_DIR = Path(__file__).resolve().parent.parent / "data_cache"

VALID_EXCHANGES = {"NSE", "BSE", "MCX"}
VALID_SEGMENTS = {"EQUITY", "DERIVATIVE", "COMMODITY"}
VALID_PRODUCTS = {
    "EQUITY": {"CNC", "INTRADAY"},
    "DERIVATIVE": {"MARGIN", "INTRADAY"},
    "COMMODITY": {"MARGIN", "INTRADAY"},
}
VALID_TXN = {"BUY", "SELL"}
VALID_ORDER_TYPES = {"LIMIT", "MARKET"}
VALID_INTERVALS = {
    "1minute", "2minute", "3minute", "4minute", "5minute",
    "10minute", "15minute", "30minute", "60minute",
    "120minute", "180minute", "240minute", "1day", "1week", "1month",
}
_RESERVED_REMARKS = {"TV-TERMINAL", "TV-WEBHOOK"}
_QUOTE_PREFIX_MAP = {
    "NSE": "NSE",
    "BSE": "BSE",
    "MCX": "MCX",
}
_INSTRUMENT_TTL_S = 24 * 3600
_TOTP_MIN_GAP_S = 60.0
_MAX_REMARKS_LEN = 100


class IndstocksError(RuntimeError):
    """Structured error raised for INDstocks API or validation failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        error_type: str = "ClientError",
        payload: dict[str, Any] | None = None,
        ambiguous_order: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        self.payload = payload or {}
        self.ambiguous_order = ambiguous_order

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": self.message,
            "error_type": self.error_type,
            "status_code": self.status_code,
            "ambiguous_order": self.ambiguous_order,
            "order_id": (self.payload.get("data") or {}).get("order_id") if isinstance(self.payload.get("data"), dict) else None,
        }


def sanitize_remarks(raw: str | None) -> str | None:
    """Trim remarks to 100 chars and guard against INDstocks reserved values."""
    if raw is None:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    txt = txt[:_MAX_REMARKS_LEN].strip()
    upper = txt.upper()
    if upper in _RESERVED_REMARKS or upper.startswith("RA:"):
        txt = f"SIG-{txt}"[:_MAX_REMARKS_LEN]
    return txt


def normalize_base_symbol(ticker: str) -> tuple[str, str]:
    """Convert RELIANCE.NS / BSE:TCS / NSE_2885 / RELIANCE -> (exchange, clean_key)."""
    s = str(ticker or "").strip().upper()
    if not s:
        return "NSE", ""
    if re.fullmatch(r"(NSE|BSE|NFO|BFO|NIDX|BIDX|MCX)_\d+", s):
        ex, sec = s.split("_", 1)
        return ex, sec
    if ":" in s:
        ex, sym = s.split(":", 1)
        return ex.strip(), sym.strip()
    if s.endswith(".NS"):
        return "NSE", s[:-3]
    if s.endswith(".BO"):
        return "BSE", s[:-3]
    return "NSE", s


def validate_order_payload(
    raw: dict[str, Any],
    *,
    max_order_value: float = 50000.0,
    ref_price: float | None = None,
) -> dict[str, Any]:
    """Validate and normalize an INDstocks POST /order request body."""
    txn_type = str(raw.get("txn_type") or "").strip().upper()
    if txn_type not in VALID_TXN:
        raise IndstocksError("txn_type must be BUY or SELL", error_type="ValidationError")

    exchange = str(raw.get("exchange") or "NSE").strip().upper()
    if exchange not in VALID_EXCHANGES:
        raise IndstocksError("exchange must be NSE, BSE, or MCX", error_type="ValidationError")

    segment = str(raw.get("segment") or "EQUITY").strip().upper()
    if segment not in VALID_SEGMENTS:
        raise IndstocksError("segment must be EQUITY, DERIVATIVE, or COMMODITY", error_type="ValidationError")

    if segment == "COMMODITY" and exchange != "MCX":
        raise IndstocksError("COMMODITY segment requires exchange=MCX", error_type="ValidationError")
    if exchange == "MCX" and segment != "COMMODITY":
        raise IndstocksError("exchange=MCX requires segment=COMMODITY", error_type="ValidationError")

    product = str(raw.get("product") or ("CNC" if segment == "EQUITY" else "MARGIN")).strip().upper()
    allowed_products = VALID_PRODUCTS[segment]
    if product not in allowed_products:
        raise IndstocksError(
            f"product {product} is invalid for {segment}; allowed: {', '.join(sorted(allowed_products))}",
            error_type="ValidationError",
        )

    order_type = str(raw.get("order_type") or "LIMIT").strip().upper()
    if order_type not in VALID_ORDER_TYPES:
        raise IndstocksError("order_type must be LIMIT or MARKET", error_type="ValidationError")

    security_id = str(raw.get("security_id") or "").strip()
    if not security_id or not security_id.isdigit():
        raise IndstocksError("security_id must be a numeric INDstocks instrument ID", error_type="ValidationError")

    try:
        qty = int(raw.get("qty"))
    except (TypeError, ValueError):
        raise IndstocksError("qty must be a positive integer", error_type="ValidationError") from None
    if qty <= 0:
        raise IndstocksError("qty must be greater than zero", error_type="ValidationError")
    if segment == "EQUITY" and qty > 75000:
        raise IndstocksError("EQUITY qty exceeds INDstocks max of 75,000 shares", error_type="ValidationError")

    body: dict[str, Any] = {
        "txn_type": txn_type,
        "exchange": exchange,
        "segment": segment,
        "product": product,
        "order_type": order_type,
        "validity": "DAY",
        "security_id": security_id,
        "qty": qty,
        "is_amo": bool(raw.get("is_amo", False)),
    }

    est_price: float | None = None
    if order_type == "LIMIT":
        try:
            limit_price = round(float(raw.get("limit_price")), 2)
        except (TypeError, ValueError):
            raise IndstocksError("limit_price must be a positive number for LIMIT orders", error_type="ValidationError") from None
        if limit_price <= 0:
            raise IndstocksError("limit_price must be greater than zero", error_type="ValidationError")
        body["limit_price"] = limit_price
        est_price = limit_price
    else:
        # Per docs: omit limit_price on MARKET orders (rejected on MCX if sent).
        est_price = float(ref_price) if ref_price and ref_price > 0 else None

    if max_order_value > 0 and est_price is not None:
        est_val = qty * est_price
        if est_val > max_order_value:
            raise IndstocksError(
                f"Estimated order value ₹{est_val:,.2f} exceeds guard cap ₹{max_order_value:,.2f} "
                "(raise INDSTOCKS_MAX_ORDER_VALUE in .env to allow larger orders).",
                error_type="RiskLimitError",
            )

    algo_id = raw.get("algo_id")
    if algo_id:
        body["algo_id"] = str(algo_id).strip()

    remarks = sanitize_remarks(raw.get("remarks"))
    if remarks:
        body["remarks"] = remarks

    return body


def mask_token(token: str) -> str:
    """Return a non-secret display mask for an access token."""
    if not token:
        return ""
    if len(token) <= 10:
        return "***"
    return f"{token[:4]}…{token[-4:]}"


class IndstocksClient:
    """Thread-safe wrapper around the INDstocks / INDmoney REST API."""

    def __init__(
        self,
        access_token: str | None = None,
        *,
        base_url: str = BASE_URL,
        token_url: str = TOKEN_URL,
        timeout: float = 12.0,
        session: requests.Session | None = None,
        allow_live_trading: bool | None = None,
        max_order_value: float | None = None,
        cache_dir: Path = CACHE_DIR,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token_url = token_url
        self.timeout = timeout
        self.session = session or requests.Session()
        self.cache_dir = Path(cache_dir)
        self._lock = threading.Lock()
        self._token = (access_token if access_token is not None else os.getenv("INDSTOCKS_TOKEN", "")).strip()
        self._token_expires_at: int | None = None
        self._last_totp_call = 0.0
        self._instruments_mem: dict[str, tuple[float, list[dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]] = {}

        if allow_live_trading is None:
            allow_live_trading = os.getenv("INDSTOCKS_LIVE_TRADING", "0").strip() == "1"
        self.allow_live_trading = bool(allow_live_trading)

        if max_order_value is None:
            try:
                max_order_value = float(os.getenv("INDSTOCKS_MAX_ORDER_VALUE", "50000") or "50000")
            except ValueError:
                max_order_value = 50000.0
        self.max_order_value = max(0.0, max_order_value)

    # ---- Session / Token Management ----

    def is_configured(self) -> bool:
        with self._lock:
            return bool(self._token)

    def set_token(self, token: str, expires_at: int | None = None) -> None:
        with self._lock:
            self._token = str(token or "").strip()
            self._token_expires_at = expires_at

    def clear_token(self) -> None:
        with self._lock:
            self._token = ""
            self._token_expires_at = None

    def status_summary(self) -> dict[str, Any]:
        with self._lock:
            tok = self._token
            exp = self._token_expires_at
        exp_iso = None
        if exp:
            try:
                exp_iso = datetime.fromtimestamp(exp, tz=timezone.utc).isoformat()
            except (OSError, ValueError):
                exp_iso = None
        return {
            "token_configured": bool(tok),
            "token_mask": mask_token(tok),
            "token_expires_at": exp,
            "token_expires_iso": exp_iso,
            "live_trading_enabled": self.allow_live_trading,
            "max_order_value": self.max_order_value,
        }

    def _auth_headers(self, json_body: bool = False) -> dict[str, str]:
        with self._lock:
            token = self._token
        if not token:
            raise IndstocksError(
                "INDstocks access token is not configured. Connect via the Broker panel or set INDSTOCKS_TOKEN.",
                status_code=401,
                error_type="TokenMissing",
            )
        headers = {"Authorization": token}
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        expect_text: bool = False,
        is_order_write: bool = False,
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = self._auth_headers(json_body=json_body is not None)
        try:
            resp = self.session.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                timeout=self.timeout,
            )
        except requests.Timeout as exc:
            raise IndstocksError(
                "INDstocks API request timed out" + (" — check order book before retrying!" if is_order_write else ""),
                status_code=504,
                error_type="TimeoutError",
                ambiguous_order=is_order_write,
            ) from exc
        except requests.RequestException as exc:
            raise IndstocksError(f"Network error contacting INDstocks: {exc}", status_code=502, error_type="NetworkError") from exc

        if expect_text:
            if resp.status_code >= 400:
                msg = resp.text[:300] or f"HTTP {resp.status_code}"
                raise IndstocksError(msg, status_code=resp.status_code, error_type="DataException")
            return resp.text

        try:
            data = resp.json()
        except ValueError:
            raise IndstocksError(
                f"Unexpected non-JSON response (HTTP {resp.status_code})",
                status_code=resp.status_code,
                error_type="InvalidResponse",
            ) from None

        if resp.status_code >= 400:
            err_type = str(data.get("error_type") or ("TokenException" if resp.status_code == 403 else "ApiError"))
            msg = str(data.get("message") or data.get("error") or data.get("debug_info") or f"HTTP {resp.status_code}")
            order_id = (data.get("data") or {}).get("order_id") if isinstance(data.get("data"), dict) else None
            ambiguous = is_order_write and resp.status_code == 512 and bool(order_id)
            if ambiguous:
                msg = f"{msg} (order_id={order_id} — verify /order-book before retrying)"
            raise IndstocksError(msg, status_code=resp.status_code, error_type=err_type, payload=data, ambiguous_order=ambiguous)

        return data

    def generate_token_totp(self, client_id: str, mpin: str, totp: str) -> dict[str, Any]:
        """Generate a daily access token via TOTP (strictly 1 call / 60s)."""
        cid = str(client_id or "").strip()
        pin = str(mpin or "").strip()
        code = str(totp or "").strip()
        if not cid or not pin or not code:
            raise IndstocksError("client_id, mpin, and totp are all required", error_type="ValidationError")

        with self._lock:
            wait = _TOTP_MIN_GAP_S - (time.time() - self._last_totp_call)
            if self._last_totp_call > 0 and wait > 0:
                raise IndstocksError(
                    f"Rate limit: wait {int(wait) + 1}s before generating another TOTP token (1/60s limit).",
                    status_code=429,
                    error_type="RateLimitError",
                )
            self._last_totp_call = time.time()

        try:
            resp = self.session.post(
                self.token_url,
                headers={"x-api-key": cid, "Content-Type": "application/json"},
                json={"mpin": pin, "totp": code},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise IndstocksError(f"Network error generating token: {exc}", status_code=502, error_type="NetworkError") from exc

        try:
            data = resp.json()
        except ValueError:
            raise IndstocksError(f"Unexpected response from token endpoint (HTTP {resp.status_code})", status_code=resp.status_code) from None

        if resp.status_code >= 400 or not data.get("token"):
            msg = str(data.get("message") or data.get("error") or f"Token generation failed (HTTP {resp.status_code})")
            raise IndstocksError(msg, status_code=resp.status_code if resp.status_code >= 400 else 400, error_type="TokenError", payload=data)

        exp = data.get("expires_in")
        exp_int = int(exp) if isinstance(exp, (int, float)) else None
        self.set_token(str(data["token"]), expires_at=exp_int)
        return self.status_summary()

    # ---- Account & Portfolio ----

    def get_profile(self) -> dict[str, Any]:
        return self._request("GET", "/user/profile")

    def get_funds(self) -> dict[str, Any]:
        return self._request("GET", "/funds")

    def get_holdings(self) -> dict[str, Any]:
        return self._request("GET", "/portfolio/holdings")

    def get_positions(self, segment: str | None = None, product: str | None = None) -> dict[str, Any]:
        params: dict[str, str] = {}
        if product and not segment:
            raise IndstocksError("segment is required when product filter is provided", error_type="ValidationError")
        if segment:
            params["segment"] = segment.lower()
        if product:
            params["product"] = product.lower()
        return self._request("GET", "/portfolio/positions", params=params or None)

    # ---- Instruments Master ----

    def load_instruments(self, source: str = "equity", force_refresh: bool = False) -> list[dict[str, Any]]:
        src = source.strip().lower()
        if src not in {"equity", "fno", "index", "mcx"}:
            raise IndstocksError("source must be equity, fno, index, or mcx", error_type="ValidationError")

        now = time.time()
        with self._lock:
            cached = self._instruments_mem.get(src)
            if cached and not force_refresh and (now - cached[0]) < _INSTRUMENT_TTL_S:
                return cached[1]

        cache_path = self.cache_dir / f"indstocks_instruments_{src}.csv"
        csv_text: str | None = None
        if not force_refresh and cache_path.exists():
            age = now - cache_path.stat().st_mtime
            if age < _INSTRUMENT_TTL_S:
                csv_text = cache_path.read_text(encoding="utf-8", errors="replace")

        if csv_text is None:
            csv_text = self._request("GET", "/market/instruments", params={"source": src}, expect_text=True)
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(csv_text, encoding="utf-8")

        rows = _parse_instruments_csv(csv_text, src)
        idx: dict[tuple[str, str], dict[str, Any]] = {}
        for rec in rows:
            ex = rec["exchange"]
            for key in (rec["trading_symbol"], rec["symbol_name"], rec["security_id"]):
                if key:
                    idx.setdefault((ex, key.upper()), rec)
        with self._lock:
            self._instruments_mem[src] = (now, rows, idx)
        return rows

    def search_instruments(self, query: str, *, exchange: str = "", limit: int = 25) -> list[dict[str, Any]]:
        rows = self.load_instruments("equity")
        q = str(query or "").strip().upper()
        ex_f = exchange.strip().upper()
        if q.endswith(".NS"):
            q = q[:-3]
            ex_f = ex_f or "NSE"
        elif q.endswith(".BO"):
            q = q[:-3]
            ex_f = ex_f or "BSE"
        hits: list[dict[str, Any]] = []
        exact: list[dict[str, Any]] = []
        for rec in rows:
            if ex_f and rec["exchange"] != ex_f:
                continue
            sym = rec["trading_symbol"].upper()
            name = rec["symbol_name"].upper()
            if not q or q in sym or q in name or q == rec["security_id"]:
                if q and (sym == q or name == q or rec["security_id"] == q):
                    exact.append(rec)
                else:
                    hits.append(rec)
                if len(exact) + len(hits) >= limit * 2:
                    break
        return (exact + hits)[:limit]

    def resolve_symbol(self, ticker: str, exchange: str = "NSE") -> dict[str, Any] | None:
        raw_ex, key = normalize_base_symbol(ticker)
        if not key:
            return None
        if raw_ex in {"NSE", "BSE", "NFO", "BFO", "NIDX", "BIDX", "MCX"} and key.isdigit():
            return {
                "exchange": raw_ex if raw_ex in VALID_EXCHANGES else "NSE",
                "security_id": key,
                "scrip_code": f"{raw_ex}_{key}",
                "trading_symbol": key,
                "symbol_name": key,
            }
        self.load_instruments("equity")
        ex_lookup = raw_ex if raw_ex in {"NSE", "BSE"} else exchange.upper()
        with self._lock:
            idx = self._instruments_mem.get("equity", (0.0, [], {}))[2]
        return idx.get((ex_lookup, key)) or idx.get(("NSE", key)) or idx.get(("BSE", key))

    # ---- Live Market Data ----

    def get_quotes(self, scrip_codes: list[str], mode: str = "full") -> dict[str, Any]:
        m = mode.strip().lower()
        if m not in {"full", "ltp", "mkt"}:
            raise IndstocksError("mode must be full, ltp, or mkt", error_type="ValidationError")
        codes = list(dict.fromkeys([c.strip().upper() for c in scrip_codes if c and c.strip()]))
        if not codes:
            raise IndstocksError("At least one scrip code is required", error_type="ValidationError")

        merged_data: dict[str, Any] = {}
        merged_errors: dict[str, Any] = {}
        for i in range(0, len(codes), 1000):
            chunk = codes[i : i + 1000]
            res = self._request("GET", f"/market/quotes/{m}", params={"scrip-codes": ",".join(chunk)})
            if isinstance(res.get("data"), dict):
                merged_data.update(res["data"])
            if isinstance(res.get("errors"), dict):
                merged_errors.update(res["errors"])
        return {"status": "success", "data": merged_data, "errors": merged_errors}

    def get_historical(
        self,
        scrip_codes: list[str],
        interval: str,
        start_ms: int,
        end_ms: int,
    ) -> dict[str, Any]:
        if interval not in VALID_INTERVALS:
            raise IndstocksError(f"Unsupported interval: {interval}", error_type="ValidationError")
        if int(start_ms) > int(end_ms):
            raise IndstocksError("start_time must not be after end_time", error_type="ValidationError")
        codes = list(dict.fromkeys([c.strip().upper() for c in scrip_codes if c and c.strip()]))
        if not codes:
            raise IndstocksError("At least one scrip code is required", error_type="ValidationError")

        merged_data: dict[str, Any] = {}
        merged_errors: dict[str, Any] = {}
        for i in range(0, len(codes), 5):
            chunk = codes[i : i + 5]
            res = self._request(
                "GET",
                f"/market/historical/{interval}",
                params={"scrip-codes": ",".join(chunk), "start_time": int(start_ms), "end_time": int(end_ms)},
            )
            if isinstance(res.get("data"), dict):
                merged_data.update(res["data"])
            if isinstance(res.get("errors"), dict):
                merged_errors.update(res["errors"])
        return {"success": True, "data": merged_data, "errors": merged_errors}

    # ---- Margin, Orders & Trades ----

    def calculate_margin(
        self,
        *,
        segment: str,
        exchange: str,
        security_id: str,
        txn_type: str,
        qty: int,
        price: float | str = "",
        product: str = "CNC",
    ) -> dict[str, Any]:
        seg = str(segment or "EQUITY").upper()
        ex = str(exchange or "NSE").upper()
        txn = str(txn_type or "BUY").upper()
        prod = str(product or "CNC").upper()
        body = {
            "segment": seg,
            "exchange": ex,
            "securityID": str(security_id).strip(),
            "txnType": txn,
            "quantity": str(int(qty)),
            "price": "" if price in ("", None, 0, "0") else str(round(float(price), 2)),
            "product": prod,
        }
        # Per docs: GET /margin accepts a JSON request body.
        return self._request("GET", "/margin", json_body=body)

    def get_order_book(self) -> dict[str, Any]:
        return self._request("GET", "/order-book")

    def get_trade_book(self, segment: str = "EQUITY") -> dict[str, Any]:
        seg = str(segment or "EQUITY").upper()
        if seg not in VALID_SEGMENTS:
            raise IndstocksError("segment must be EQUITY, DERIVATIVE, or COMMODITY", error_type="ValidationError")
        return self._request("GET", "/trade-book", params={"segment": seg})

    def place_order(
        self,
        raw_order: dict[str, Any],
        *,
        dry_run: bool = True,
        confirm: bool = False,
        ref_price: float | None = None,
    ) -> dict[str, Any]:
        body = validate_order_payload(raw_order, max_order_value=self.max_order_value, ref_price=ref_price)
        if dry_run:
            return {"status": "dry_run", "dry_run": True, "request_payload": body}
        if not self.allow_live_trading:
            raise IndstocksError(
                "Live trading is disabled on this server (INDSTOCKS_LIVE_TRADING=0). "
                "Use Dry-Run Preview, or set INDSTOCKS_LIVE_TRADING=1 in .env on a whitelisted static-IP host.",
                status_code=403,
                error_type="LiveTradingDisabled",
            )
        if not confirm:
            raise IndstocksError(
                "Explicit confirmation (confirm=true) is required to submit a real order.",
                status_code=400,
                error_type="ConfirmationRequired",
            )
        return self._request("POST", "/order", json_body=body, is_order_write=True)

    def modify_order(
        self,
        *,
        order_id: str,
        segment: str,
        qty: int,
        limit_price: float,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> dict[str, Any]:
        oid = str(order_id or "").strip()
        seg = str(segment or "EQUITY").upper()
        if not oid:
            raise IndstocksError("order_id is required", error_type="ValidationError")
        if seg not in VALID_SEGMENTS:
            raise IndstocksError("Invalid segment", error_type="ValidationError")
        q = int(qty)
        lp = round(float(limit_price), 2)
        if q <= 0 or lp <= 0:
            raise IndstocksError("qty and limit_price must be greater than zero", error_type="ValidationError")
        body = {"order_id": oid, "segment": seg, "qty": q, "limit_price": lp}
        if dry_run:
            return {"status": "dry_run", "dry_run": True, "request_payload": body}
        if not self.allow_live_trading:
            raise IndstocksError("Live trading is disabled (INDSTOCKS_LIVE_TRADING=0).", status_code=403, error_type="LiveTradingDisabled")
        if not confirm:
            raise IndstocksError("Explicit confirmation required to modify a live order.", status_code=400, error_type="ConfirmationRequired")
        return self._request("POST", "/order/modify", json_body=body, is_order_write=True)

    def cancel_order(
        self,
        *,
        order_id: str,
        segment: str,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> dict[str, Any]:
        oid = str(order_id or "").strip()
        seg = str(segment or "EQUITY").upper()
        if not oid:
            raise IndstocksError("order_id is required", error_type="ValidationError")
        if seg not in VALID_SEGMENTS:
            raise IndstocksError("Invalid segment", error_type="ValidationError")
        body = {"order_id": oid, "segment": seg}
        if dry_run:
            return {"status": "dry_run", "dry_run": True, "request_payload": body}
        if not self.allow_live_trading:
            raise IndstocksError("Live trading is disabled (INDSTOCKS_LIVE_TRADING=0).", status_code=403, error_type="LiveTradingDisabled")
        if not confirm:
            raise IndstocksError("Explicit confirmation required to cancel a live order.", status_code=400, error_type="ConfirmationRequired")
        return self._request("POST", "/order/cancel", json_body=body, is_order_write=True)


def _parse_instruments_csv(csv_text: str, source: str) -> list[dict[str, Any]]:
    reader = csv.reader(io.StringIO(csv_text))
    header = next(reader, None)
    if not header:
        return []
    rows: list[dict[str, Any]] = []
    if source == "index":
        # Per docs: index CSV has 3 positional cols (EXCH, INDEX_NAME, SECURITY_ID)
        for col in reader:
            if len(col) < 3:
                continue
            ex = col[0].strip().upper()
            name = col[1].strip()
            sec = col[2].strip()
            prefix = "NIDX" if ex == "NSE" else "BIDX"
            rows.append({
                "exchange": ex,
                "security_id": sec,
                "scrip_code": f"{prefix}_{sec}",
                "trading_symbol": name,
                "symbol_name": name,
                "series": "IDX",
                "tick_size": 0.05,
            })
        return rows

    col_idx = {name.strip().upper(): i for i, name in enumerate(header)}

    def _get(col: list[str], key: str) -> str:
        i = col_idx.get(key)
        return col[i].strip() if i is not None and i < len(col) else ""

    for col in reader:
        if not col:
            continue
        ex = _get(col, "EXCH").upper()
        sec = _get(col, "SECURITY_ID")
        tsym = _get(col, "TRADING_SYMBOL")
        series = _get(col, "SERIES").upper()
        if not sec or not ex:
            continue
        # For cash equities prefer EQ/BE series when deduplicating
        if source == "equity" and series and series not in {"EQ", "BE", "BZ", "ETF", "SM"}:
            continue
        tick_raw = _get(col, "TICK_SIZE")
        try:
            tick = round(float(tick_raw) / 100.0, 4) if tick_raw else 0.05
        except ValueError:
            tick = 0.05
        prefix = _QUOTE_PREFIX_MAP.get(ex, ex)
        rows.append({
            "exchange": ex,
            "security_id": sec,
            "scrip_code": f"{prefix}_{sec}",
            "trading_symbol": tsym,
            "symbol_name": _get(col, "SYMBOL_NAME") or tsym,
            "series": series,
            "isin": _get(col, "ISIN"),
            "tick_size": tick,
            "freeze_qty": _get(col, "FREEZE_QTY"),
            "sector": _get(col, "SECTOR"),
        })
    return rows
