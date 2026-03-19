"""
Binance Futures Testnet REST API client.

Design principles:
  - Single Responsibility: only handles HTTP + signing, nothing else.
  - Retry logic with exponential back-off for transient failures.
  - Rate-limit awareness: reads X-MBX-USED-WEIGHT headers and warns early.
  - All public methods are fully type-annotated.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

from bot.logging_config import setup_logging

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://testnet.binancefuture.com"
_RECV_WINDOW = 5_000        # ms – keeps timestamps tight
_TIMEOUT = 10               # seconds per HTTP call
_MAX_RETRIES = 3
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_RATE_WARN_THRESHOLD = 800  # warn when used-weight exceeds this (limit=1200)

logger = setup_logging()


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class BinanceAPIError(Exception):
    """Binance returned a well-formed error payload."""

    def __init__(self, code: int, message: str, status_http: int = 0) -> None:
        self.code = code
        self.message = message
        self.status_http = status_http
        super().__init__(f"Binance error {code}: {message}")

    @property
    def is_retryable(self) -> bool:
        # -1003 = too many requests, -1021 = timestamp drift
        return self.status_http in _RETRY_STATUSES or self.code in {-1003}


class NetworkError(OSError):
    """Wraps urllib network failures."""


# ---------------------------------------------------------------------------
# Response dataclass
# ---------------------------------------------------------------------------

@dataclass
class APIResponse:
    """Raw API response with metadata."""
    data: Any
    http_status: int
    used_weight: int = 0
    latency_ms: float = 0.0


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

@dataclass
class BinanceClient:
    """
    Thin, stateless wrapper around the Binance Futures REST API.

    Uses only ``urllib`` from the standard library — no third-party deps.
    """

    api_key: str
    api_secret: str
    base_url: str = DEFAULT_BASE_URL

    # Internal state
    _used_weight: int = field(default=0, init=False, repr=False)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _sign(self, params: dict[str, Any]) -> dict[str, Any]:
        """Append HMAC-SHA256 signature in-place and return the dict."""
        qs = urllib.parse.urlencode(params)
        sig = hmac.new(
            self.api_secret.encode(),
            qs.encode(),
            hashlib.sha256,
        ).hexdigest()
        params["signature"] = sig
        return params

    def _build_headers(self) -> dict[str, str]:
        return {
            "X-MBX-APIKEY": self.api_key,
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "TradingBot/2.0 (python stdlib)",
        }

    def _parse_response(self, response: urllib.request.addinfourl, latency: float) -> APIResponse:
        body = response.read().decode("utf-8")
        status = response.status  # type: ignore[attr-defined]
        used_weight = int(response.headers.get("X-MBX-USED-WEIGHT-1M", 0))
        self._used_weight = used_weight

        if used_weight >= _RATE_WARN_THRESHOLD:
            logger.warning(
                "Rate-limit warning: used weight %d / 1200 (1-min window)", used_weight
            )

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            logger.error("Non-JSON response (HTTP %s): %s", status, body[:200])
            raise NetworkError(f"Unexpected non-JSON response (HTTP {status})")

        if isinstance(data, dict) and "code" in data and data["code"] != 200:
            raise BinanceAPIError(data["code"], data.get("msg", ""), status)

        return APIResponse(data=data, http_status=status, used_weight=used_weight, latency_ms=latency)

    def _request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any],
        *,
        signed: bool = True,
    ) -> APIResponse:
        """Execute an HTTP request with retry + exponential back-off."""
        if signed:
            params["timestamp"] = int(time.time() * 1000)
            params["recvWindow"] = _RECV_WINDOW
            self._sign(params)

        url = f"{self.base_url.rstrip('/')}{endpoint}"
        headers = self._build_headers()

        safe_params = {k: v for k, v in params.items() if k != "signature"}
        logger.debug("%s %s | params=%s", method, url, safe_params)

        last_exc: Exception = RuntimeError("No attempts made")
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                t0 = time.perf_counter()
                if method == "POST":
                    encoded = urllib.parse.urlencode(params).encode()
                    req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
                else:
                    full_url = f"{url}?{urllib.parse.urlencode(params)}"
                    req = urllib.request.Request(full_url, headers=headers, method="GET")

                with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                    latency = (time.perf_counter() - t0) * 1000
                    logger.debug("HTTP %s — %.0f ms", resp.status, latency)
                    return self._parse_response(resp, latency)

            except urllib.error.HTTPError as exc:
                latency = (time.perf_counter() - t0) * 1000
                body = exc.read().decode("utf-8", errors="replace")
                logger.debug("HTTPError %s body: %s", exc.code, body[:300])
                try:
                    payload = json.loads(body)
                    api_err = BinanceAPIError(payload["code"], payload.get("msg", ""), exc.code)
                    if not api_err.is_retryable or attempt == _MAX_RETRIES:
                        raise api_err
                    last_exc = api_err
                except (json.JSONDecodeError, KeyError):
                    if exc.code not in _RETRY_STATUSES or attempt == _MAX_RETRIES:
                        raise NetworkError(f"HTTP {exc.code}: {body[:200]}") from exc
                    last_exc = exc

            except urllib.error.URLError as exc:
                logger.warning("Network error (attempt %d/%d): %s", attempt, _MAX_RETRIES, exc.reason)
                last_exc = NetworkError(str(exc.reason))
                if attempt == _MAX_RETRIES:
                    raise last_exc from exc

            except TimeoutError as exc:
                logger.warning("Timeout (attempt %d/%d)", attempt, _MAX_RETRIES)
                last_exc = exc
                if attempt == _MAX_RETRIES:
                    raise NetworkError("Request timed out after retries.") from exc

            # Exponential back-off: 0.5s, 1s, 2s
            sleep = 0.5 * (2 ** (attempt - 1))
            logger.info("Retrying in %.1fs…", sleep)
            time.sleep(sleep)

        raise last_exc  # type: ignore[misc]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def place_order(
        self,
        *,
        symbol: str,
        side: str,
        order_type: str,
        quantity: float,
        price: Optional[float] = None,
        stop_price: Optional[float] = None,
        time_in_force: str = "GTC",
    ) -> dict[str, Any]:
        """Place a new futures order. Returns the raw Binance response dict."""
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "quantity": quantity,
        }
        if order_type == "LIMIT":
            params["price"] = price
            params["timeInForce"] = time_in_force
        if order_type == "STOP_MARKET":
            params["stopPrice"] = stop_price

        logger.info(
            "ORDER REQUEST  symbol=%s  side=%s  type=%s  qty=%s  price=%s  stopPrice=%s",
            symbol, side, order_type, quantity, price, stop_price,
        )
        resp = self._request("POST", "/fapi/v1/order", params)
        logger.info(
            "ORDER RESPONSE  orderId=%s  status=%s  execQty=%s  avgPrice=%s  latency=%.0fms",
            resp.data.get("orderId"),
            resp.data.get("status"),
            resp.data.get("executedQty"),
            resp.data.get("avgPrice"),
            resp.latency_ms,
        )
        return resp.data

    def get_order(self, symbol: str, order_id: int) -> dict[str, Any]:
        """Query a single order by ID."""
        params = {"symbol": symbol, "orderId": order_id}
        logger.debug("Querying order %s for %s", order_id, symbol)
        return self._request("GET", "/fapi/v1/order", params).data

    def cancel_order(self, symbol: str, order_id: int) -> dict[str, Any]:
        """Cancel an open order."""
        params = {"symbol": symbol, "orderId": order_id}
        logger.info("Cancelling order %s for %s", order_id, symbol)
        return self._request("DELETE", "/fapi/v1/order", params).data

    def get_open_orders(self, symbol: Optional[str] = None) -> list[dict[str, Any]]:
        """Return all open orders, optionally filtered by symbol."""
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol
        return self._request("GET", "/fapi/v1/openOrders", params).data  # type: ignore[return-value]

    def get_account(self) -> dict[str, Any]:
        """Return account and balance information."""
        return self._request("GET", "/fapi/v2/account", {}).data

    def get_exchange_info(self, symbol: Optional[str] = None) -> dict[str, Any]:
        """Return exchange metadata (no auth required)."""
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol
        return self._request("GET", "/fapi/v1/exchangeInfo", params, signed=False).data

    @property
    def used_weight(self) -> int:
        """Last observed 1-minute used weight for rate-limit monitoring."""
        return self._used_weight
