"""
TWAP (Time-Weighted Average Price) execution engine.

Splits a large order into N equal child slices and places them at regular
intervals, reducing market impact.

This is a bonus feature that demonstrates algorithmic order execution.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from bot.client import BinanceClient, BinanceAPIError, NetworkError
from bot.logging_config import setup_logging
from bot.terminal import (
    section_header, kv_table, success, error, warn, info,
    C_GOLD, C_GREEN, C_RED, C_CYAN, C_GREY, C_WHITE, C_ORANGE,
    BOLD, RESET, status_badge,
)
from bot.validators import validate_symbol, validate_side, validate_quantity, ValidationError

logger = setup_logging()


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class TWAPConfig:
    """Configuration for a TWAP execution."""
    symbol: str
    side: str
    total_quantity: float
    slices: int
    interval_seconds: float

    def __post_init__(self) -> None:
        if self.slices < 2:
            raise ValueError("TWAP requires at least 2 slices.")
        if self.interval_seconds < 1:
            raise ValueError("Interval must be at least 1 second.")

    @property
    def slice_quantity(self) -> float:
        """Quantity per child order, rounded to 6 decimal places."""
        return round(self.total_quantity / self.slices, 6)

    @property
    def total_duration_seconds(self) -> float:
        return self.interval_seconds * (self.slices - 1)


@dataclass
class SliceResult:
    """Result of a single TWAP slice."""
    slice_num: int
    order_id: Optional[int]
    status: str
    executed_qty: float
    avg_price: float
    timestamp: float = field(default_factory=time.time)
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class TWAPResult:
    """Aggregated result of the full TWAP execution."""
    config: TWAPConfig
    slices: list[SliceResult]

    @property
    def slices_ok(self) -> int:
        return sum(1 for s in self.slices if s.ok)

    @property
    def slices_failed(self) -> int:
        return len(self.slices) - self.slices_ok

    @property
    def total_executed_qty(self) -> float:
        return sum(s.executed_qty for s in self.slices)

    @property
    def vwap(self) -> float:
        """Volume-weighted average price across all filled slices."""
        filled = [s for s in self.slices if s.ok and s.avg_price > 0]
        if not filled:
            return 0.0
        total_value = sum(s.avg_price * s.executed_qty for s in filled)
        total_qty = sum(s.executed_qty for s in filled)
        return total_value / total_qty if total_qty > 0 else 0.0


# ---------------------------------------------------------------------------
# Execution engine
# ---------------------------------------------------------------------------

class TWAPExecutor:
    """
    Executes a TWAP order by sending child MARKET orders at fixed intervals.

    Args:
        client:     Authenticated BinanceClient.
        config:     TWAPConfig describing the execution plan.
        on_slice:   Optional callback called after each slice with SliceResult.
        dry_run:    If True, simulate without placing real orders.
    """

    def __init__(
        self,
        client: BinanceClient,
        config: TWAPConfig,
        on_slice: Optional[Callable[[SliceResult], None]] = None,
        dry_run: bool = False,
    ) -> None:
        self.client = client
        self.config = config
        self.on_slice = on_slice
        self.dry_run = dry_run
        self._cancelled = False

    def cancel(self) -> None:
        """Signal the executor to stop after the current slice."""
        self._cancelled = True
        logger.warning("TWAP cancellation requested.")

    def run(self) -> TWAPResult:
        """Execute the TWAP strategy. Blocks until all slices are sent."""
        cfg = self.config
        results: list[SliceResult] = []

        _print_twap_plan(cfg)

        for i in range(1, cfg.slices + 1):
            if self._cancelled:
                print(warn(f"TWAP cancelled after {i - 1}/{cfg.slices} slices."))
                break

            logger.info(
                "TWAP slice %d/%d | symbol=%s side=%s qty=%s",
                i, cfg.slices, cfg.symbol, cfg.side, cfg.slice_quantity,
            )

            slice_result = self._execute_slice(i, cfg.slice_quantity)
            results.append(slice_result)

            if self.on_slice:
                self.on_slice(slice_result)

            _print_slice_result(slice_result, cfg.slices)

            # Wait before next slice (skip wait after last slice)
            if i < cfg.slices and not self._cancelled:
                _countdown(cfg.interval_seconds, i, cfg.slices)

        result = TWAPResult(config=cfg, slices=results)
        _print_twap_summary(result)
        return result

    def _execute_slice(self, slice_num: int, quantity: float) -> SliceResult:
        """Place one child MARKET order."""
        if self.dry_run:
            # Simulate a fill with a mock price
            fake_price = 84_000.0 + (slice_num * 10)
            logger.debug("DRY RUN: slice %d simulated fill @ %.2f", slice_num, fake_price)
            return SliceResult(
                slice_num=slice_num,
                order_id=9_000_000 + slice_num,
                status="FILLED",
                executed_qty=quantity,
                avg_price=fake_price,
            )

        try:
            data = self.client.place_order(
                symbol=self.config.symbol,
                side=self.config.side,
                order_type="MARKET",
                quantity=quantity,
            )
            return SliceResult(
                slice_num=slice_num,
                order_id=data.get("orderId"),
                status=data.get("status", "UNKNOWN"),
                executed_qty=float(data.get("executedQty", 0)),
                avg_price=float(data.get("avgPrice", 0)),
            )
        except (BinanceAPIError, NetworkError) as exc:
            logger.error("TWAP slice %d failed: %s", slice_num, exc)
            return SliceResult(
                slice_num=slice_num,
                order_id=None,
                status="ERROR",
                executed_qty=0.0,
                avg_price=0.0,
                error=str(exc),
            )


# ---------------------------------------------------------------------------
# Printing helpers
# ---------------------------------------------------------------------------

def _print_twap_plan(cfg: TWAPConfig) -> None:
    rows = [
        ("Symbol",          f"{C_GOLD}{BOLD}{cfg.symbol}{RESET}"),
        ("Side",            f"{C_GREEN if cfg.side == 'BUY' else C_RED}{BOLD}{cfg.side}{RESET}"),
        ("Total Quantity",  str(cfg.total_quantity)),
        ("Slices",          str(cfg.slices)),
        ("Qty / Slice",     str(cfg.slice_quantity)),
        ("Interval",        f"{cfg.interval_seconds:.0f}s"),
        ("Est. Duration",   f"{cfg.total_duration_seconds:.0f}s "
                            f"({cfg.total_duration_seconds / 60:.1f} min)"),
    ]
    print(section_header("TWAP Execution Plan"))
    print(kv_table(rows))
    print()


def _print_slice_result(s: SliceResult, total: int) -> None:
    bar_filled = int((s.slice_num / total) * 30)
    bar = f"{C_GREEN}{'█' * bar_filled}{C_GREY}{'░' * (30 - bar_filled)}{RESET}"

    if s.ok:
        line = (
            f"  {C_GREY}[{s.slice_num:02d}/{total}]{RESET} {bar}  "
            f"{status_badge(s.status)}  "
            f"{C_CYAN}qty={s.executed_qty}{RESET}  "
            f"{C_CYAN}avgPrice={s.avg_price:.2f}{RESET}"
        )
    else:
        line = (
            f"  {C_GREY}[{s.slice_num:02d}/{total}]{RESET} {bar}  "
            f"{C_RED}{BOLD}FAILED{RESET}  {C_GREY}{s.error}{RESET}"
        )
    print(line)


def _countdown(seconds: float, current_slice: int, total: int) -> None:
    """Print a countdown line (overwrites in-place if TTY)."""
    import sys
    is_tty = sys.stdout.isatty()
    remaining = seconds
    step = 0.5
    while remaining > 0:
        msg = (
            f"  {C_GREY}Next slice ({current_slice + 1}/{total}) in "
            f"{remaining:.0f}s…{RESET}"
        )
        if is_tty:
            print(f"\r{msg}   ", end="", flush=True)
        time.sleep(min(step, remaining))
        remaining -= step
    if is_tty:
        print("\r" + " " * 60 + "\r", end="", flush=True)


def _print_twap_summary(result: TWAPResult) -> None:
    ok_colour = C_GREEN if result.slices_failed == 0 else C_ORANGE
    rows = [
        ("Slices sent",     f"{result.slices_ok} / {len(result.slices)}"),
        ("Slices failed",   f"{C_RED if result.slices_failed else C_GREY}{result.slices_failed}{RESET}"),
        ("Total executed",  f"{result.total_executed_qty:.6f}"),
        ("VWAP",            f"{result.vwap:.4f}" if result.vwap else "N/A"),
    ]
    print(section_header("TWAP Summary"))
    print(kv_table(rows))
    if result.slices_failed == 0:
        print(success(f"TWAP complete — VWAP = {result.vwap:.4f}"))
    else:
        print(warn(f"TWAP finished with {result.slices_failed} failed slice(s)."))


# ---------------------------------------------------------------------------
# Convenience entry-point used by CLI
# ---------------------------------------------------------------------------

def run_twap(
    client: BinanceClient,
    symbol: str,
    side: str,
    total_quantity: object,
    slices: int,
    interval: float,
    dry_run: bool = False,
) -> Optional[TWAPResult]:
    """Validate inputs and run a TWAP execution. Returns None on validation failure."""
    try:
        sym = validate_symbol(symbol)
        sd = validate_side(side)
        qty = validate_quantity(total_quantity)
    except ValidationError as exc:
        print(error(f"Validation error ({exc.field}): {exc.reason}"))
        return None

    try:
        cfg = TWAPConfig(
            symbol=sym,
            side=sd,
            total_quantity=qty,
            slices=slices,
            interval_seconds=interval,
        )
    except ValueError as exc:
        print(error(str(exc)))
        return None

    executor = TWAPExecutor(client=client, config=cfg, dry_run=dry_run)

    try:
        return executor.run()
    except KeyboardInterrupt:
        executor.cancel()
        print(warn("TWAP interrupted by user."))
        return None
