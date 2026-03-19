"""
Unit tests for the trading bot.

Run with:
    python -m pytest tests/ -v
    # or without pytest:
    python -m unittest discover tests/
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from bot.validators import (
    ValidationError,
    validate_symbol,
    validate_side,
    validate_order_type,
    validate_quantity,
    validate_price,
    validate_stop_price,
    validate_order,
    OrderParams,
)


# ---------------------------------------------------------------------------
# Symbol validation
# ---------------------------------------------------------------------------

class TestValidateSymbol(unittest.TestCase):

    def test_valid_symbols(self):
        self.assertEqual(validate_symbol("BTCUSDT"), "BTCUSDT")
        self.assertEqual(validate_symbol("btcusdt"), "BTCUSDT")  # lowercase normalised
        self.assertEqual(validate_symbol("  ETHUSDT  "), "ETHUSDT")  # whitespace stripped

    def test_invalid_symbols(self):
        for bad in ["", "BTC-USDT", "BTC/USDT", "123BTC", "BTC!USDT", "A"]:
            with self.subTest(symbol=bad):
                with self.assertRaises(ValidationError) as ctx:
                    validate_symbol(bad)
                self.assertEqual(ctx.exception.field, "symbol")


# ---------------------------------------------------------------------------
# Side validation
# ---------------------------------------------------------------------------

class TestValidateSide(unittest.TestCase):

    def test_valid_sides(self):
        self.assertEqual(validate_side("BUY"), "BUY")
        self.assertEqual(validate_side("sell"), "SELL")
        self.assertEqual(validate_side("  Buy  "), "BUY")

    def test_invalid_sides(self):
        for bad in ["LONG", "SHORT", "bid", "", "buy sell"]:
            with self.subTest(side=bad):
                with self.assertRaises(ValidationError) as ctx:
                    validate_side(bad)
                self.assertEqual(ctx.exception.field, "side")


# ---------------------------------------------------------------------------
# Order type validation
# ---------------------------------------------------------------------------

class TestValidateOrderType(unittest.TestCase):

    def test_valid_types(self):
        self.assertEqual(validate_order_type("MARKET"), "MARKET")
        self.assertEqual(validate_order_type("limit"), "LIMIT")
        self.assertEqual(validate_order_type("stop_market"), "STOP_MARKET")

    def test_invalid_types(self):
        for bad in ["TWAP", "OCO", "stop", "", "Market Order"]:
            with self.subTest(otype=bad):
                with self.assertRaises(ValidationError):
                    validate_order_type(bad)


# ---------------------------------------------------------------------------
# Quantity validation
# ---------------------------------------------------------------------------

class TestValidateQuantity(unittest.TestCase):

    def test_valid_quantities(self):
        self.assertAlmostEqual(validate_quantity("0.001"), 0.001)
        self.assertAlmostEqual(validate_quantity(1.5), 1.5)
        self.assertAlmostEqual(validate_quantity("100"), 100.0)

    def test_zero_or_negative(self):
        for bad in [0, -1, "-0.5", "0"]:
            with self.subTest(qty=bad):
                with self.assertRaises(ValidationError) as ctx:
                    validate_quantity(bad)
                self.assertEqual(ctx.exception.field, "quantity")

    def test_non_numeric(self):
        for bad in ["abc", None, "", "1,000"]:
            with self.subTest(qty=bad):
                with self.assertRaises(ValidationError):
                    validate_quantity(bad)

    def test_sanity_limit(self):
        with self.assertRaises(ValidationError):
            validate_quantity(2_000_000)


# ---------------------------------------------------------------------------
# Price validation
# ---------------------------------------------------------------------------

class TestValidatePrice(unittest.TestCase):

    def test_market_no_price(self):
        self.assertIsNone(validate_price(None, "MARKET"))

    def test_market_with_price_raises(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_price(50000, "MARKET")
        self.assertEqual(ctx.exception.field, "price")

    def test_limit_requires_price(self):
        with self.assertRaises(ValidationError):
            validate_price(None, "LIMIT")

    def test_limit_valid_price(self):
        self.assertAlmostEqual(validate_price("50000.5", "LIMIT"), 50000.5)

    def test_limit_negative_price(self):
        with self.assertRaises(ValidationError):
            validate_price(-100, "LIMIT")

    def test_stop_market_ignores_price(self):
        # stop_market uses stop_price, so price is not required/used
        self.assertIsNone(validate_price(None, "STOP_MARKET"))


# ---------------------------------------------------------------------------
# Stop price validation
# ---------------------------------------------------------------------------

class TestValidateStopPrice(unittest.TestCase):

    def test_non_stop_order_no_stop_price(self):
        self.assertIsNone(validate_stop_price(None, "MARKET"))
        self.assertIsNone(validate_stop_price(None, "LIMIT"))

    def test_non_stop_order_with_stop_price_raises(self):
        with self.assertRaises(ValidationError):
            validate_stop_price(50000, "MARKET")

    def test_stop_market_requires_stop_price(self):
        with self.assertRaises(ValidationError):
            validate_stop_price(None, "STOP_MARKET")

    def test_stop_market_valid(self):
        self.assertAlmostEqual(validate_stop_price("48000", "STOP_MARKET"), 48000.0)


# ---------------------------------------------------------------------------
# Composite validate_order
# ---------------------------------------------------------------------------

class TestValidateOrder(unittest.TestCase):

    def test_market_order(self):
        params = validate_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity=0.001)
        self.assertIsInstance(params, OrderParams)
        self.assertEqual(params.symbol, "BTCUSDT")
        self.assertIsNone(params.price)

    def test_limit_order(self):
        params = validate_order(symbol="ETHUSDT", side="SELL", order_type="LIMIT",
                                quantity=0.1, price=2000.0)
        self.assertEqual(params.price, 2000.0)
        self.assertEqual(params.time_in_force, "GTC")

    def test_stop_market_order(self):
        params = validate_order(symbol="BTCUSDT", side="BUY", order_type="STOP_MARKET",
                                quantity=0.001, stop_price=90000)
        self.assertEqual(params.stop_price, 90000.0)

    def test_limit_missing_price_raises(self):
        with self.assertRaises(ValidationError):
            validate_order(symbol="BTCUSDT", side="BUY", order_type="LIMIT", quantity=0.001)

    def test_returns_frozen_dataclass(self):
        params = validate_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity=0.001)
        with self.assertRaises((AttributeError, TypeError)):
            params.symbol = "ETHUSDT"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Client (mocked network)
# ---------------------------------------------------------------------------

class TestBinanceClientSigning(unittest.TestCase):
    """Test signing logic without making real HTTP calls."""

    def setUp(self):
        from bot.client import BinanceClient
        self.client = BinanceClient(api_key="test_key", api_secret="test_secret")

    def test_sign_adds_signature(self):
        params = {"symbol": "BTCUSDT", "timestamp": 1_700_000_000_000}
        signed = self.client._sign(params)
        self.assertIn("signature", signed)
        self.assertIsInstance(signed["signature"], str)
        self.assertEqual(len(signed["signature"]), 64)  # SHA256 hex = 64 chars

    def test_sign_is_deterministic(self):
        params = {"symbol": "BTCUSDT", "side": "BUY", "timestamp": 123456789}
        sig1 = self.client._sign(dict(params))["signature"]
        sig2 = self.client._sign(dict(params))["signature"]
        self.assertEqual(sig1, sig2)

    def test_different_secrets_give_different_sigs(self):
        from bot.client import BinanceClient
        c1 = BinanceClient(api_key="k", api_secret="secret_a")
        c2 = BinanceClient(api_key="k", api_secret="secret_b")
        p = {"ts": 1}
        s1 = c1._sign(dict(p))["signature"]
        s2 = c2._sign(dict(p))["signature"]
        self.assertNotEqual(s1, s2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
