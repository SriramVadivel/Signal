"""Self-hosted local/VPS bridge server for Signal + INDstocks (INDmoney) API.

Usage:
    python server.py
    # Then open http://127.0.0.1:8787/#broker

Why a local server is required:
- Access tokens must never be stored in static GitHub Pages HTML or browser localStorage.
- INDstocks requires a whitelisted static IP for live order placement/modify/cancel
  (NSE Circular NSE/INVG/67858). Run this server on a host with your whitelisted IP.
"""
from __future__ import annotations

import json
import mimetypes
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from scanner.indstocks import IndstocksClient, IndstocksError

ROOT_DIR = Path(__file__).resolve().parent
_MAX_BODY_BYTES = 256 * 1024
_ALLOWED_STATIC_FILES = {"index.html", "bt_summary.json"}
_ALLOWED_STATIC_DIRS = {"bt_trades"}
_DEFAULT_SCREENER_MAX = 600


def load_dotenv(path: Path = ROOT_DIR / ".env") -> None:
    """Minimal .env reader (does not override existing environment variables)."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def is_same_origin(origin: str, host: str) -> bool:
    """Reject cross-site browser requests against the local trading API."""
    if not origin:
        return True
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"}:
        return False
    origin_host = parsed.netloc.lower()
    req_host = (host or "").lower()
    if origin_host == req_host:
        return True
    loopback = {"127.0.0.1", "localhost", "[::1]"}
    return (parsed.hostname or "").lower() in loopback and (req_host.split(":")[0].lower() in loopback)


def _read_tickers_file() -> list[str]:
    tf = ROOT_DIR / "Tickers.txt"
    if not tf.is_file():
        return []
    out: list[str] = []
    for line in tf.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


class SignalApiHandler(BaseHTTPRequestHandler):
    client: IndstocksClient  # Attached by create_server()
    bind_host: str = "127.0.0.1"
    server_version = "SignalINDstocks/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] {format % args}", flush=True)

    # ---- Helpers ----

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(length_raw)
        except ValueError:
            raise IndstocksError("Invalid Content-Length header", status_code=400) from None
        if length < 0 or length > _MAX_BODY_BYTES:
            raise IndstocksError("Request body too large", status_code=413)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise IndstocksError("Invalid JSON body", status_code=400) from None
        if not isinstance(obj, dict):
            raise IndstocksError("JSON body must be an object", status_code=400)
        return obj

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if not is_same_origin(origin, host):
            self._send_json({"error": "Cross-origin request blocked"}, status=403)
            return False
        return True

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        if ".." in clean.split("/"):
            self._send_json({"error": "Forbidden"}, status=403)
            return
        parts = clean.split("/")
        allowed = (len(parts) == 1 and parts[0] in _ALLOWED_STATIC_FILES) or (
            len(parts) == 2 and parts[0] in _ALLOWED_STATIC_DIRS and parts[1].endswith(".json")
        )
        if not allowed:
            self._send_json({"error": "Not found"}, status=404)
            return
        target = (ROOT_DIR / clean).resolve()
        if not str(target).startswith(str(ROOT_DIR.resolve())) or not target.is_file():
            self._send_json({"error": "Not found"}, status=404)
            return
        data = target.read_bytes()
        ctype, _ = mimetypes.guess_type(target.name)
        self.send_response(200)
        self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Cache-Control", "no-store" if target.name == "index.html" else "max-age=60")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ---- HTTP Verbs ----

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            if path == "/api/health":
                summary = self.client.status_summary()
                summary.update({"status": "ok", "bind_host": self.bind_host, "server": "signal-indstocks"})
                self._send_json(summary)
            elif path == "/api/indstocks/profile":
                self._send_json(self.client.get_profile())
            elif path == "/api/indstocks/funds":
                self._send_json(self.client.get_funds())
            elif path == "/api/indstocks/holdings":
                self._send_json(self.client.get_holdings())
            elif path == "/api/indstocks/positions":
                seg = (qs.get("segment") or [""])[0].strip() or None
                prod = (qs.get("product") or [""])[0].strip() or None
                self._send_json(self.client.get_positions(segment=seg, product=prod))
            elif path == "/api/indstocks/orders":
                self._send_json(self.client.get_order_book())
            elif path == "/api/indstocks/trades":
                seg = (qs.get("segment") or ["EQUITY"])[0].strip().upper()
                self._send_json(self.client.get_trade_book(segment=seg))
            elif path == "/api/indstocks/instruments/search":
                q = (qs.get("q") or [""])[0]
                ex = (qs.get("exchange") or [""])[0]
                try:
                    limit = min(50, max(1, int((qs.get("limit") or ["25"])[0])))
                except ValueError:
                    limit = 25
                hits = self.client.search_instruments(q, exchange=ex, limit=limit)
                self._send_json({"status": "success", "data": hits})
            elif path == "/api/indstocks/quotes":
                raw_syms = (qs.get("symbols") or [""])[0]
                mode = (qs.get("mode") or ["full"])[0]
                symbols = [s.strip() for s in raw_syms.split(",") if s.strip()]
                self._handle_quotes(symbols, mode)
            elif path == "/api/indstocks/historical":
                sym = (qs.get("symbol") or [""])[0].strip()
                interval = (qs.get("interval") or ["1day"])[0].strip()
                try:
                    days = min(360, max(1, int((qs.get("days") or ["30"])[0])))
                except ValueError:
                    days = 30
                rec = self.client.resolve_symbol(sym)
                if not rec:
                    raise IndstocksError(f"Symbol not found in INDstocks instruments: {sym}", status_code=404)
                end_ms = int(time.time() * 1000)
                start_ms = end_ms - days * 86400 * 1000
                res = self.client.get_historical([rec["scrip_code"]], interval, start_ms, end_ms)
                res["instrument"] = rec
                self._send_json(res)
            else:
                self._send_json({"error": f"Unknown API endpoint: {path}"}, status=404)
        except IndstocksError as exc:
            self._send_json(exc.to_dict(), status=exc.status_code)
        except Exception as exc:  # pragma: no cover - safety net
            self._send_json({"error": f"Internal server error: {exc}"}, status=500)

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_origin():
            return
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/indstocks/session":
                tok = str(body.get("access_token") or "").strip()
                if not tok:
                    raise IndstocksError("access_token is required", error_type="ValidationError")
                self.client.set_token(tok)
                # Verify token immediately against /user/profile so invalid tokens fail fast
                try:
                    profile = self.client.get_profile()
                except IndstocksError:
                    self.client.clear_token()
                    raise
                self._send_json({"status": "connected", **self.client.status_summary(), "profile": profile.get("data", {})})
            elif path == "/api/indstocks/token/totp":
                summary = self.client.generate_token_totp(
                    str(body.get("client_id") or ""),
                    str(body.get("mpin") or ""),
                    str(body.get("totp") or ""),
                )
                profile = self.client.get_profile()
                self._send_json({"status": "connected", **summary, "profile": profile.get("data", {})})
            elif path == "/api/indstocks/instruments/refresh":
                src = str(body.get("source") or "equity")
                rows = self.client.load_instruments(src, force_refresh=True)
                self._send_json({"status": "success", "source": src, "count": len(rows)})
            elif path == "/api/indstocks/margin":
                res = self.client.calculate_margin(
                    segment=str(body.get("segment") or "EQUITY"),
                    exchange=str(body.get("exchange") or "NSE"),
                    security_id=str(body.get("security_id") or ""),
                    txn_type=str(body.get("txn_type") or "BUY"),
                    qty=int(body.get("qty") or 1),
                    price=body.get("limit_price") or body.get("price") or "",
                    product=str(body.get("product") or "CNC"),
                )
                self._send_json(res)
            elif path == "/api/indstocks/order":
                ref_price = body.get("ref_price")
                res = self.client.place_order(
                    body,
                    dry_run=bool(body.get("dry_run", True)),
                    confirm=bool(body.get("confirm", False)),
                    ref_price=float(ref_price) if ref_price not in (None, "") else None,
                )
                self._send_json(res)
            elif path == "/api/indstocks/order/modify":
                res = self.client.modify_order(
                    order_id=str(body.get("order_id") or ""),
                    segment=str(body.get("segment") or "EQUITY"),
                    qty=int(body.get("qty") or 0),
                    limit_price=float(body.get("limit_price") or 0),
                    dry_run=bool(body.get("dry_run", True)),
                    confirm=bool(body.get("confirm", False)),
                )
                self._send_json(res)
            elif path == "/api/indstocks/order/cancel":
                res = self.client.cancel_order(
                    order_id=str(body.get("order_id") or ""),
                    segment=str(body.get("segment") or "EQUITY"),
                    dry_run=bool(body.get("dry_run", True)),
                    confirm=bool(body.get("confirm", False)),
                )
                self._send_json(res)
            elif path == "/api/indstocks/screener/refresh":
                raw_syms = body.get("symbols")
                symbols = [str(s) for s in raw_syms[:_DEFAULT_SCREENER_MAX]] if isinstance(raw_syms, list) and raw_syms else _read_tickers_file()
                self._handle_screener_refresh(symbols)
            else:
                self._send_json({"error": f"Unknown API endpoint: {path}"}, status=404)
        except IndstocksError as exc:
            self._send_json(exc.to_dict(), status=exc.status_code)
        except (TypeError, ValueError) as exc:
            self._send_json({"error": f"Invalid request parameter: {exc}", "error_type": "ValidationError"}, status=400)
        except Exception as exc:  # pragma: no cover - safety net
            self._send_json({"error": f"Internal server error: {exc}"}, status=500)

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._check_origin():
            return
        path = urlparse(self.path).path
        if path == "/api/indstocks/session":
            self.client.clear_token()
            self._send_json({"status": "disconnected", **self.client.status_summary()})
            return
        self._send_json({"error": f"Unknown API endpoint: {path}"}, status=404)

    def _handle_quotes(self, symbols: list[str], mode: str) -> None:
        if not symbols:
            raise IndstocksError("symbols query param is required", error_type="ValidationError")
        resolved: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        scrip_codes: list[str] = []
        for sym in symbols:
            rec = self.client.resolve_symbol(sym)
            if rec:
                resolved[rec["scrip_code"]] = rec
                scrip_codes.append(rec["scrip_code"])
            else:
                missing.append(sym)
        if not scrip_codes:
            raise IndstocksError(f"Could not resolve any symbol: {', '.join(missing)}", status_code=404)
        res = self.client.get_quotes(scrip_codes, mode=mode)
        res["resolved"] = resolved
        res["missing"] = missing
        self._send_json(res)

    def _handle_screener_refresh(self, symbols: list[str]) -> None:
        if not symbols:
            raise IndstocksError("No tickers available to refresh", error_type="ValidationError")
        ticker_by_code: dict[str, list[str]] = {}
        meta_by_ticker: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for tk in symbols:
            rec = self.client.resolve_symbol(tk)
            if not rec:
                missing.append(tk)
                continue
            sc = rec["scrip_code"]
            ticker_by_code.setdefault(sc, []).append(tk)
            meta_by_ticker[tk] = {"scrip_code": sc, "security_id": rec["security_id"], "exchange": rec["exchange"]}
        if not ticker_by_code:
            raise IndstocksError("No screener tickers matched INDstocks instruments", status_code=404)
        res = self.client.get_quotes(list(ticker_by_code.keys()), mode="full")
        data = res.get("data") or {}
        updates: dict[str, dict[str, Any]] = {}
        for sc, q in data.items():
            for tk in ticker_by_code.get(sc, []):
                updates[tk] = {
                    **meta_by_ticker[tk],
                    "ltp": q.get("live_price"),
                    "chg_pct": q.get("day_change_percentage"),
                    "chg": q.get("day_change"),
                    "open": q.get("day_open"),
                    "high": q.get("day_high"),
                    "low": q.get("day_low"),
                    "prev_close": q.get("prev_close"),
                    "volume": q.get("volume"),
                }
        self._send_json({
            "status": "success",
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(updates),
            "missing_count": len(missing),
            "quotes": updates,
            "errors": res.get("errors") or {},
        })


def create_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    client: IndstocksClient | None = None,
) -> ThreadingHTTPServer:
    broker = client or IndstocksClient()

    class BoundHandler(SignalApiHandler):
        pass

    BoundHandler.client = broker
    BoundHandler.bind_host = host
    return ThreadingHTTPServer((host, port), BoundHandler)


def main() -> None:
    load_dotenv()
    host = os.getenv("INDSTOCKS_BIND_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.getenv("INDSTOCKS_PORT", "8787"))
    except ValueError:
        port = 8787
    client = IndstocksClient()
    srv = create_server(host=host, port=port, client=client)
    mode = "LIVE TRADING ENABLED" if client.allow_live_trading else "DRY-RUN ONLY (INDSTOCKS_LIVE_TRADING=0)"
    tok = "configured" if client.is_configured() else "not set (connect via #broker UI)"
    print(f"Signal + INDstocks server listening on http://{host}:{port}/#broker", flush=True)
    print(f"Mode: {mode} | Max order value: ₹{client.max_order_value:,.0f} | Token: {tok}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.", flush=True)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
