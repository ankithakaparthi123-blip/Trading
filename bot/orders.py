"""
Order orchestration layer.

Sits between the CLI and the API client.  Responsible for:
  - Calling validation
  - Calling the client
  - Formatting and printing the result
  - Returning structured data (not raw dicts) to callers
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

from bot.client import BinanceClient, BinanceAPIError, NetworkError
from bot.logging_config import setup_logging
from bot.terminal import (
    kv_table, status_badge, success, error, info, section_header, print_spinner,
    C_GOLD, C_GREEN, C_RED, C_CYAN, C_WHITE, C_GREY, BOLD, RESET,
)
from bot.validators import OrderParams, ValidationError, validate_order

logger = setup_logging()


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OrderResult:
    """Structured result returned to callers after order placement."""
    ok: bool
    order_id: Optional[int] = None
    client_order_id: Optional[str] = None
    symbol: Optional[str] = None
    side: Optional[str] = None
    order_type: Optional[str] = None
    status: Optional[str] = None
    orig_qty: Optional[str] = None
    executed_qty: Optional[str] = None
    avg_price: Optional[str] = None
    price: Optional[str] = None
    raw: Optional[dict[str, Any]] = None
    error_msg: Optional[str] = None

    @classmethod
    def from_response(cls, data: dict[str, Any]) -> "OrderResult":
        return cls(
            ok=True,
            order_id=data.get("orderId"),
            client_order_id=data.get("clientOrderId"),
            symbol=data.get("symbol"),
            side=data.get("side"),
            order_type=data.get("type"),
            status=data.get("status"),
            orig_qty=data.get("origQty"),
            executed_qty=data.get("executedQty"),
            avg_price=data.get("avgPrice"),
            price=data.get("price"),
            raw=data,
        )

    @classmethod
    def from_error(cls, msg: str) -> "OrderResult":
        return cls(ok=False, error_msg=msg)


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _print_request_summary(params: OrderParams) -> None:
    rows = [
        ("Symbol",     f"{C_GOLD}{BOLD}{params.symbol}{RESET}"),
        ("Side",       f"{C_GREEN if params.side == 'BUY' else C_RED}{BOLD}{params.side}{RESET}"),
        ("Type",       params.order_type),
        ("Quantity",   str(params.quantity)),
    ]
    if params.price is not None:
        rows.append(("Limit Price", f"{params.price:,.2f}"))
    if params.stop_price is not None:
        rows.append(("Stop Price", f"{params.stop_price:,.2f}"))
    if params.order_type == "LIMIT":
        rows.append(("Time in Force", params.time_in_force))

    print(section_header("Order Request"))
    print(kv_table(rows))


def _print_order_response(result: OrderResult) -> None:
    rows = [
        ("Order ID",     str(result.order_id)),
        ("Client ID",    result.client_order_id or "N/A"),
        ("Symbol",       result.symbol or "N/A"),
        ("Side",         result.side or "N/A"),
        ("Type",         result.order_type or "N/A"),
        ("Status",       status_badge(result.status or "")),
        ("Qty (orig)",   result.orig_qty or "N/A"),
        ("Qty (filled)", result.executed_qty or "N/A"),
        ("Avg Price",    result.avg_price or "N/A"),
        ("Limit Price",  result.price or "N/A"),
    ]
    print(section_header("Order Response"))
    print(kv_table(rows))


# ---------------------------------------------------------------------------
# Main entry-point
# ---------------------------------------------------------------------------

def place_order(
    client: BinanceClient,
    *,
    symbol: str,
    side: str,
    order_type: str,
    quantity: object,
    price: object = None,
    stop_price: object = None,
    time_in_force: str = "GTC",
) -> OrderResult:
    """
    Validate, place, and display an order.

    Returns an ``OrderResult`` — callers check ``.ok`` to determine success.
    """

    # ── 1. Validate ────────────────────────────────────────────────────────
    try:
        params = validate_order(
            symbol=symbol,
            side=side,
            order_type=order_type,
            quantity=quantity,
            price=price,
            stop_price=stop_price,
            time_in_force=time_in_force,
        )
    except ValidationError as exc:
        logger.error("Validation error [%s]: %s", exc.field, exc.reason)
        print(error(f"Validation error ({exc.field}): {exc.reason}"))
        if exc.hint:
            print(info(f"Hint: {exc.hint}"))
        return OrderResult.from_error(str(exc))

    # ── 2. Print summary ───────────────────────────────────────────────────
    _print_request_summary(params)

    # ── 3. Place order ─────────────────────────────────────────────────────
    print_spinner("Sending order to Binance Futures Testnet")
    t0 = time.perf_counter()

    try:
        response = client.place_order(
            symbol=params.symbol,
            side=params.side,
            order_type=params.order_type,
            quantity=params.quantity,
            price=params.price,
            stop_price=params.stop_price,
            time_in_force=params.time_in_force,
        )
    except BinanceAPIError as exc:
        logger.error("API error %d: %s", exc.code, exc.message)
        print(error(f"Binance API error ({exc.code}): {exc.message}"))
        _print_api_error_hint(exc.code)
        return OrderResult.from_error(str(exc))
    except NetworkError as exc:
        logger.error("Network error: %s", exc)
        print(error(f"Network error: {exc}"))
        print(info("Check your internet connection and try again."))
        return OrderResult.from_error(str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unexpected error")
        print(error(f"Unexpected error: {exc}"))
        return OrderResult.from_error(str(exc))

    elapsed = (time.perf_counter() - t0) * 1000
    result = OrderResult.from_response(response)

    # ── 4. Display result ──────────────────────────────────────────────────
    _print_order_response(result)
    print(success(f"Order placed in {elapsed:.0f}ms  ·  orderId={result.order_id}"))
    return result


def _print_api_error_hint(code: int) -> None:
    """Print a helpful hint for common Binance API error codes."""
    hints = {
        -1121: "Unknown symbol. Double-check the trading pair, e.g. BTCUSDT.",
        -1111: "Precision issue — reduce decimal places on quantity or price.",
        -2019: "Insufficient margin. Your testnet account may need more funds.",
        -1013: "Invalid quantity. Check the symbol's minimum order size.",
        -1003: "Rate limit exceeded. Wait a moment before retrying.",
        -1021: "Timestamp out of sync. Check your system clock.",
    }
    hint = hints.get(code)
    if hint:
        print(info(f"Hint: {hint}"))
