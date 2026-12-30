from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from scanner.indstocks import (
    IndstocksClient,
    IndstocksError,
    mask_token,
    normalize_base_symbol,
    sanitize_remarks,
    validate_order_payload,
)
from server import create_server, is_same_origin


class _FakeResp:
    def __init__(self, status_code: int, json_data: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("no json")
        return self._json


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append({"method": method, "url": url, **kwargs})
        return self._handler(method, url, kwargs)

    def post(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self._handler("POST", url, kwargs)


def test_normalize_and_remarks_sanitization():
    assert normalize_base_symbol("RELIANCE.NS") == ("NSE", "RELIANCE")
    assert normalize_base_symbol("tcs.bo") == ("BSE", "TCS")
    assert normalize_base_symbol("NSE_2885") == ("NSE", "2885")
    assert normalize_base_symbol("BSE:INFY") == ("BSE", "INFY")

    assert sanitize_remarks("TV-TERMINAL") == "SIG-TV-TERMINAL"
    assert sanitize_remarks("tv-webhook") == "SIG-tv-webhook"
    assert sanitize_remarks("RA:secret") == "SIG-RA:secret"
    assert len(sanitize_remarks("x" * 150) or "") == 100
    assert sanitize_remarks("   ") is None


def test_validate_order_payload_rules():
    lim = validate_order_payload({
        "txn_type": "BUY",
        "exchange": "NSE",
        "segment": "EQUITY",
        "product": "CNC",
        "order_type": "LIMIT",
        "security_id": "2885",
        "qty": 2,
        "limit_price": 1250.5,
        "remarks": "signal/RELIANCE/1D",
    })
    assert lim["validity"] == "DAY"
    assert lim["limit_price"] == 1250.5

    mkt = validate_order_payload({
        "txn_type": "SELL",
        "exchange": "NSE",
        "segment": "EQUITY",
        "product": "INTRADAY",
        "order_type": "MARKET",
        "security_id": "2885",
        "qty": 1,
        "limit_price": 999,  # Must be omitted for MARKET orders
    })
    assert "limit_price" not in mkt

    with pytest.raises(IndstocksError, match="guard cap"):
        validate_order_payload({
            "txn_type": "BUY", "exchange": "NSE", "segment": "EQUITY", "product": "CNC",
            "order_type": "LIMIT", "security_id": "2885", "qty": 100, "limit_price": 1000,
        }, max_order_value=50000)

    with pytest.raises(IndstocksError, match="MCX"):
        validate_order_payload({
            "txn_type": "BUY", "exchange": "NSE", "segment": "COMMODITY", "product": "MARGIN",
            "order_type": "LIMIT", "security_id": "123", "qty": 1, "limit_price": 100,
        })


def test_client_instruments_quotes_margin_and_order_safety(tmp_path: Path):
    csv_data = (
        "EXCH,SEGMENT,SECURITY_ID,INSTRUMENT_NAME,EXPIRY_CODE,TRADING_SYMBOL,LOT_UNITS,CUSTOM_SYMBOL,"
        "EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE,TICK_SIZE,EXPIRY_FLAG,SEM_EXCH_INSTRUMENT_TYPE,SERIES,"
        "SYMBOL_NAME,UNDERLYING_SCRIP_NAME,FREEZE_QTY,UPPER_LIMIT,LOWER_LIMIT,ISIN,GENERAL_FACTOR,"
        "DELIVERY_UNIT,INTRADAY_LEVERAGE,HAIRCUT_PERCENTAGE,PLEDGE_ELIGIBLE,SECTOR\n"
        "NSE,E,2885,EQUITY,0,RELIANCE,1,Reliance,,, ,5,,EQ,EQ,RELIANCE,,75000,1500,1100,INE002A01018,0,,5,10,true,Energy\n"
    )

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResp:
        assert kwargs["headers"]["Authorization"] == "tok_secret_12345"
        if "/market/instruments" in url:
            return _FakeResp(200, text=csv_data)
        if "/market/quotes/full" in url:
            return _FakeResp(200, {"status": "success", "data": {"NSE_2885": {"live_price": 1310.25, "day_change_percentage": 0.8}}})
        if "/margin" in url:
            assert method == "GET"
            assert kwargs["json"]["securityID"] == "2885"
            assert kwargs["json"]["quantity"] == "2"
            return _FakeResp(200, {"status": "success", "data": {"total_margin": 2620.5, "charges": {"brokerage": 10, "total_charges": 11.8}}})
        if url.endswith("/order"):
            return _FakeResp(512, {"message": "Unable to confirm order outcome", "data": {"order_id": "EQ-999"}})
        return _FakeResp(200, {"status": "success", "data": {}})

    fake = _FakeSession(handler)
    client = IndstocksClient(
        access_token="tok_secret_12345",
        session=fake,  # type: ignore[arg-type]
        allow_live_trading=False,
        cache_dir=tmp_path,
    )
    assert mask_token("tok_secret_12345") == "tok_…2345"

    rec = client.resolve_symbol("RELIANCE.NS")
    assert rec is not None and rec["scrip_code"] == "NSE_2885" and rec["tick_size"] == 0.05

    q = client.get_quotes(["NSE_2885"])
    assert q["data"]["NSE_2885"]["live_price"] == 1310.25

    mg = client.calculate_margin(segment="EQUITY", exchange="NSE", security_id="2885", txn_type="BUY", qty=2, price=1310.25)
    assert mg["data"]["total_margin"] == 2620.5

    # Dry-run never hits POST /order
    pre_calls = len(fake.calls)
    dry = client.place_order({
        "txn_type": "BUY", "exchange": "NSE", "segment": "EQUITY", "product": "CNC",
        "order_type": "LIMIT", "security_id": "2885", "qty": 2, "limit_price": 1310.0,
    }, dry_run=True)
    assert dry["dry_run"] is True
    assert len(fake.calls) == pre_calls

    # Live blocked when allow_live_trading=False
    with pytest.raises(IndstocksError, match="Live trading is disabled"):
        client.place_order({
            "txn_type": "BUY", "exchange": "NSE", "segment": "EQUITY", "product": "CNC",
            "order_type": "LIMIT", "security_id": "2885", "qty": 1, "limit_price": 1310.0,
        }, dry_run=False, confirm=True)

    # HTTP 512 with order_id surfaces ambiguous_order=True without retrying
    client.allow_live_trading = True
    pre_order_calls = len(fake.calls)
    with pytest.raises(IndstocksError) as ei:
        client.place_order({
            "txn_type": "BUY", "exchange": "NSE", "segment": "EQUITY", "product": "CNC",
            "order_type": "LIMIT", "security_id": "2885", "qty": 1, "limit_price": 1310.0,
        }, dry_run=False, confirm=True)
    assert ei.value.ambiguous_order is True
    assert len(fake.calls) == pre_order_calls + 1


def test_server_health_csrf_and_dry_run_route(tmp_path: Path):
    assert is_same_origin("http://127.0.0.1:8787", "127.0.0.1:8787") is True
    assert is_same_origin("http://localhost:3000", "127.0.0.1:8787") is True
    assert is_same_origin("https://evil.example", "127.0.0.1:8787") is False

    client = IndstocksClient(access_token="tok_hidden_abcdef", allow_live_trading=False, cache_dir=tmp_path)
    srv = create_server(host="127.0.0.1", port=0, client=client)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
            health = json.loads(r.read().decode())
        assert health["server"] == "signal-indstocks"
        assert health["token_configured"] is True
        assert health["live_trading_enabled"] is False
        assert "tok_hidden_abcdef" not in json.dumps(health)

        # Cross-origin POST rejected
        req_csrf = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/indstocks/order",
            data=b"{}",
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_csrf, timeout=5)
        assert exc.value.code == 403

        # Dry-run order succeeds cleanly
        order_body = json.dumps({
            "txn_type": "BUY", "exchange": "NSE", "segment": "EQUITY", "product": "CNC",
            "order_type": "LIMIT", "security_id": "2885", "qty": 1, "limit_price": 1300.0, "dry_run": True,
        }).encode()
        req_dry = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/indstocks/order",
            data=order_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_dry, timeout=5) as r:
            res = json.loads(r.read().decode())
        assert res["dry_run"] is True
        assert res["request_payload"]["security_id"] == "2885"
    finally:
        srv.shutdown()
        srv.server_close()
