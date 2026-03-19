"""
Additional tests for TWAP engine and client retry logic.

Extends the main test suite in test_bot.py.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch, call

from bot.twap import TWAPConfig, TWAPExecutor, TWAPResult, SliceResult
from bot.validators import ValidationError
from bot.twap import run_twap


class TestTWAPConfig(unittest.TestCase):

    def test_slice_quantity_divides_evenly(self):
        cfg = TWAPConfig("BTCUSDT", "BUY", total_quantity=0.006, slices=3, interval_seconds=5)
        self.assertAlmostEqual(cfg.slice_quantity, 0.002)

    def test_slice_quantity_rounds_correctly(self):
        cfg = TWAPConfig("BTCUSDT", "BUY", total_quantity=0.001, slices=3, interval_seconds=5)
        # 0.001 / 3 = 0.000333… → rounded to 6dp
        self.assertAlmostEqual(cfg.slice_quantity, 0.000333, places=6)

    def test_total_duration(self):
        cfg = TWAPConfig("BTCUSDT", "BUY", total_quantity=0.01, slices=5, interval_seconds=10)
        # 5 slices → 4 gaps
        self.assertAlmostEqual(cfg.total_duration_seconds, 40.0)

    def test_min_slices_enforced(self):
        with self.assertRaises(ValueError):
            TWAPConfig("BTCUSDT", "BUY", total_quantity=0.01, slices=1, interval_seconds=5)

    def test_min_interval_enforced(self):
        with self.assertRaises(ValueError):
            TWAPConfig("BTCUSDT", "BUY", total_quantity=0.01, slices=3, interval_seconds=0.5)


class TestTWAPExecutor(unittest.TestCase):

    def _make_client(self, responses):
        """Return a mock client whose place_order returns each response in turn."""
        client = MagicMock()
        client.place_order.side_effect = responses
        return client

    def test_dry_run_sends_no_real_orders(self):
        client = MagicMock()
        cfg = TWAPConfig("BTCUSDT", "BUY", total_quantity=0.003, slices=3, interval_seconds=1)
        executor = TWAPExecutor(client=client, config=cfg, dry_run=True)
        result = executor.run()
        client.place_order.assert_not_called()
        self.assertEqual(len(result.slices), 3)
        self.assertTrue(all(s.ok for s in result.slices))

    def test_all_slices_placed_in_order(self):
        responses = [
            {"orderId": 100 + i, "status": "FILLED", "executedQty": "0.001", "avgPrice": f"{84000 + i * 10}"}
            for i in range(3)
        ]
        client = self._make_client(responses)
        cfg = TWAPConfig("BTCUSDT", "BUY", total_quantity=0.003, slices=3, interval_seconds=1)

        # Patch sleep so test runs instantly
        with patch("bot.twap.time.sleep"):
            executor = TWAPExecutor(client=client, config=cfg)
            result = executor.run()

        self.assertEqual(client.place_order.call_count, 3)
        self.assertEqual(result.slices_ok, 3)
        self.assertEqual(result.slices_failed, 0)

    def test_failed_slice_recorded_correctly(self):
        from bot.client import BinanceAPIError
        responses = [
            {"orderId": 1, "status": "FILLED", "executedQty": "0.001", "avgPrice": "84000"},
            BinanceAPIError(-2019, "Margin insufficient"),
            {"orderId": 3, "status": "FILLED", "executedQty": "0.001", "avgPrice": "84020"},
        ]
        client = self._make_client(responses)
        cfg = TWAPConfig("BTCUSDT", "BUY", total_quantity=0.003, slices=3, interval_seconds=1)

        with patch("bot.twap.time.sleep"):
            executor = TWAPExecutor(client=client, config=cfg)
            result = executor.run()

        self.assertEqual(result.slices_ok, 2)
        self.assertEqual(result.slices_failed, 1)
        self.assertIsNotNone(result.slices[1].error)

    def test_cancel_stops_execution(self):
        client = MagicMock()
        client.place_order.return_value = {
            "orderId": 1, "status": "FILLED", "executedQty": "0.001", "avgPrice": "84000"
        }
        cfg = TWAPConfig("BTCUSDT", "BUY", total_quantity=0.005, slices=5, interval_seconds=1)

        slice_count = [0]
        def on_slice(s):
            slice_count[0] += 1
            if slice_count[0] == 2:
                executor.cancel()

        with patch("bot.twap.time.sleep"):
            executor = TWAPExecutor(client=client, config=cfg, on_slice=on_slice)
            result = executor.run()

        # Should stop after 2 slices
        self.assertLessEqual(len(result.slices), 3)


class TestTWAPResult(unittest.TestCase):

    def _make_result(self, avg_prices, qtys):
        slices = [
            SliceResult(i + 1, 100 + i, "FILLED", q, p)
            for i, (p, q) in enumerate(zip(avg_prices, qtys))
        ]
        cfg = TWAPConfig("BTCUSDT", "BUY", sum(qtys), len(slices), 5)
        return TWAPResult(config=cfg, slices=slices)

    def test_vwap_calculation(self):
        result = self._make_result([100.0, 200.0], [1.0, 1.0])
        # VWAP = (100*1 + 200*1) / 2 = 150
        self.assertAlmostEqual(result.vwap, 150.0)

    def test_vwap_weighted(self):
        result = self._make_result([100.0, 200.0], [3.0, 1.0])
        # VWAP = (100*3 + 200*1) / 4 = 500/4 = 125
        self.assertAlmostEqual(result.vwap, 125.0)

    def test_total_executed_qty(self):
        result = self._make_result([84000.0, 84010.0, 84020.0], [0.001, 0.001, 0.001])
        self.assertAlmostEqual(result.total_executed_qty, 0.003)


class TestRunTWAPValidation(unittest.TestCase):

    def test_invalid_symbol_returns_none(self):
        client = MagicMock()
        result = run_twap(client, "BTC-USDT", "BUY", 0.01, 3, 5)
        self.assertIsNone(result)
        client.place_order.assert_not_called()

    def test_invalid_side_returns_none(self):
        client = MagicMock()
        result = run_twap(client, "BTCUSDT", "LONG", 0.01, 3, 5)
        self.assertIsNone(result)

    def test_zero_quantity_returns_none(self):
        client = MagicMock()
        result = run_twap(client, "BTCUSDT", "BUY", 0, 3, 5)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
