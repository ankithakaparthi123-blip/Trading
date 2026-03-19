"""
Input validation for the trading bot.

Every public function either returns the normalised value or raises
``ValidationError`` with a clear, actionable message.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VALID_SIDES: frozenset[str] = frozenset({"BUY", "SELL"})
VALID_ORDER_TYPES: frozenset[str] = frozenset({"MARKET", "LIMIT", "STOP_MARKET"})
_SYMBOL_RE = re.compile(r"^[A-Z]{2,20}$")

# Reasonable sanity limits (not enforced by Binance, but catch typos)
MAX_QUANTITY = 1_000_000.0
MAX_PRICE = 10_000_000.0


# ---------------------------------------------------------------------------
# Exception
# ---------------------------------------------------------------------------

class ValidationError(ValueError):
    """Raised when user-supplied input fails validation."""

    def __init__(self, field: str, value: object, reason: str, hint: str = "") -> None:
        self.field = field
        self.value = value
        self.reason = reason
        self.hint = hint
        msg = f"[{field}] {reason}"
        if hint:
            msg += f"  →  {hint}"
        super().__init__(msg)


# ---------------------------------------------------------------------------
# Validated order dataclass
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OrderParams:
    """Fully validated order parameters, ready to send to the API."""
    symbol: str
    side: str
    order_type: str
    quantity: float
    price: Optional[float]
    stop_price: Optional[float]
    time_in_force: str


# ---------------------------------------------------------------------------
# Individual field validators
# ---------------------------------------------------------------------------

def validate_symbol(symbol: str) -> str:
    s = symbol.strip().upper()
    if not _SYMBOL_RE.match(s):
        raise ValidationError(
            field="symbol",
            value=symbol,
            reason=f"'{symbol}' is not a valid Binance symbol.",
            hint="Use uppercase letters only, e.g. BTCUSDT, ETHUSDT.",
        )
    return s


def validate_side(side: str) -> str:
    s = side.strip().upper()
    if s not in VALID_SIDES:
        raise ValidationError(
            field="side",
            value=side,
            reason=f"'{side}' is not a valid side.",
            hint=f"Choose one of: {', '.join(sorted(VALID_SIDES))}.",
        )
    return s


def validate_order_type(order_type: str) -> str:
    t = order_type.strip().upper()
    if t not in VALID_ORDER_TYPES:
        raise ValidationError(
            field="type",
            value=order_type,
            reason=f"'{order_type}' is not a supported order type.",
            hint=f"Choose one of: {', '.join(sorted(VALID_ORDER_TYPES))}.",
        )
    return t


def validate_quantity(quantity: object) -> float:
    try:
        q = float(quantity)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        raise ValidationError(
            field="quantity",
            value=quantity,
            reason="Quantity must be a number.",
            hint="Example: 0.001",
        )
    if q <= 0:
        raise ValidationError(
            field="quantity",
            value=quantity,
            reason="Quantity must be greater than zero.",
        )
    if q > MAX_QUANTITY:
        raise ValidationError(
            field="quantity",
            value=quantity,
            reason=f"Quantity {q} exceeds sanity limit of {MAX_QUANTITY:,}.",
            hint="Did you accidentally add extra zeros?",
        )
    return q


def validate_price(price: object, order_type: str) -> Optional[float]:
    if order_type == "MARKET":
        if price is not None:
            raise ValidationError(
                field="price",
                value=price,
                reason="MARKET orders execute at the best available price.",
                hint="Remove --price when using --type MARKET.",
            )
        return None

    if order_type == "STOP_MARKET":
        # stop_price is validated separately; price is not used
        return None

    # LIMIT requires price
    if price is None:
        raise ValidationError(
            field="price",
            value=None,
            reason="LIMIT orders require a price.",
            hint="Add --price <value>.",
        )
    try:
        p = float(price)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        raise ValidationError(
            field="price",
            value=price,
            reason="Price must be a positive number.",
        )
    if p <= 0:
        raise ValidationError(
            field="price",
            value=price,
            reason="Price must be greater than zero.",
        )
    if p > MAX_PRICE:
        raise ValidationError(
            field="price",
            value=price,
            reason=f"Price {p:,} exceeds sanity limit of {MAX_PRICE:,}.",
            hint="Did you accidentally add extra zeros?",
        )
    return p


def validate_stop_price(stop_price: object, order_type: str) -> Optional[float]:
    if order_type != "STOP_MARKET":
        if stop_price is not None:
            raise ValidationError(
                field="stop-price",
                value=stop_price,
                reason="--stop-price is only used with STOP_MARKET orders.",
                hint="Remove --stop-price or change --type to STOP_MARKET.",
            )
        return None

    if stop_price is None:
        raise ValidationError(
            field="stop-price",
            value=None,
            reason="STOP_MARKET orders require --stop-price.",
            hint="Add --stop-price <trigger_price>.",
        )
    try:
        sp = float(stop_price)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        raise ValidationError(
            field="stop-price",
            value=stop_price,
            reason="Stop price must be a positive number.",
        )
    if sp <= 0:
        raise ValidationError(
            field="stop-price",
            value=stop_price,
            reason="Stop price must be greater than zero.",
        )
    return sp


def validate_time_in_force(tif: str, order_type: str) -> str:
    valid = {"GTC", "IOC", "FOK"}
    t = tif.strip().upper()
    if order_type != "LIMIT":
        return "GTC"  # ignored for non-LIMIT orders
    if t not in valid:
        raise ValidationError(
            field="time-in-force",
            value=tif,
            reason=f"'{tif}' is not valid.",
            hint=f"Choose one of: {', '.join(sorted(valid))}.",
        )
    return t


# ---------------------------------------------------------------------------
# Composite validator — validates all fields together
# ---------------------------------------------------------------------------

def validate_order(
    *,
    symbol: str,
    side: str,
    order_type: str,
    quantity: object,
    price: object = None,
    stop_price: object = None,
    time_in_force: str = "GTC",
) -> OrderParams:
    """
    Validate every field and return an immutable ``OrderParams`` on success.

    Raises ``ValidationError`` with a descriptive message on the first failure.
    """
    sym = validate_symbol(symbol)
    sd = validate_side(side)
    ot = validate_order_type(order_type)
    qty = validate_quantity(quantity)
    p = validate_price(price, ot)
    sp = validate_stop_price(stop_price, ot)
    tif = validate_time_in_force(time_in_force, ot)

    return OrderParams(
        symbol=sym,
        side=sd,
        order_type=ot,
        quantity=qty,
        price=p,
        stop_price=sp,
        time_in_force=tif,
    )
