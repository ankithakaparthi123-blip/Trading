"""
CLI entry point for the Binance Futures Testnet Trading Bot.

Subcommands
───────────
  order   – Place a single order (scripting / non-interactive)
  watch   – Place an order then poll its status until filled or cancelled
  account – Show account balances

Interactive mode
────────────────
  Running with no subcommand launches a guided interactive prompt.

Credentials
───────────
  Resolved in priority order:
    1. --api-key / --api-secret flags
    2. BINANCE_API_KEY / BINANCE_API_SECRET environment variables
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from bot.client import BinanceClient, BinanceAPIError, NetworkError
from bot.logging_config import setup_logging
from bot.orders import place_order
from bot.twap import run_twap
from bot.terminal import (
    banner, section_header, kv_table, success, error, info, warn,
    C_GOLD, C_GREEN, C_RED, C_CYAN, C_WHITE, C_GREY, BOLD, RESET, C_BLUE,
    status_badge,
)
from bot.validators import VALID_SIDES, VALID_ORDER_TYPES, ValidationError

logger = setup_logging()


# ---------------------------------------------------------------------------
# Credential resolution
# ---------------------------------------------------------------------------

def _resolve_credentials(args: argparse.Namespace) -> tuple[str, str]:
    api_key = getattr(args, "api_key", None) or os.environ.get("BINANCE_API_KEY", "")
    api_secret = getattr(args, "api_secret", None) or os.environ.get("BINANCE_API_SECRET", "")
    if not api_key or not api_secret:
        print(error("API credentials are missing."))
        print(info("Set BINANCE_API_KEY and BINANCE_API_SECRET env vars, or use --api-key / --api-secret."))
        sys.exit(1)
    return api_key, api_secret


# ---------------------------------------------------------------------------
# Subcommand: order
# ---------------------------------------------------------------------------

def _cmd_order(args: argparse.Namespace) -> int:
    print(banner())
    api_key, api_secret = _resolve_credentials(args)
    client = BinanceClient(api_key=api_key, api_secret=api_secret, base_url=args.base_url)

    result = place_order(
        client,
        symbol=args.symbol,
        side=args.side,
        order_type=args.type,
        quantity=args.quantity,
        price=args.price,
        stop_price=args.stop_price,
        time_in_force=args.time_in_force,
    )
    return 0 if result.ok else 1


# ---------------------------------------------------------------------------
# Subcommand: watch
# ---------------------------------------------------------------------------

def _cmd_watch(args: argparse.Namespace) -> int:
    """Place an order, then poll its status every N seconds."""
    print(banner())
    api_key, api_secret = _resolve_credentials(args)
    client = BinanceClient(api_key=api_key, api_secret=api_secret, base_url=args.base_url)

    result = place_order(
        client,
        symbol=args.symbol,
        side=args.side,
        order_type=args.type,
        quantity=args.quantity,
        price=args.price,
        stop_price=args.stop_price,
        time_in_force=args.time_in_force,
    )

    if not result.ok or result.order_id is None:
        return 1

    # Poll until terminal state or timeout
    terminal_states = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
    interval = getattr(args, "interval", 3)
    max_polls = getattr(args, "max_polls", 20)

    print(section_header("Watching Order"))
    print(info(f"Polling every {interval}s (max {max_polls} attempts)…\n"))

    for i in range(1, max_polls + 1):
        time.sleep(interval)
        try:
            data = client.get_order(result.symbol or args.symbol, result.order_id)
        except (BinanceAPIError, NetworkError) as exc:
            print(warn(f"Poll {i} failed: {exc}"))
            continue

        status = data.get("status", "")
        exec_qty = data.get("executedQty", "0")
        avg_price = data.get("avgPrice", "0")

        print(
            f"  {C_GREY}[{i:02d}]{RESET}  "
            f"Status: {status_badge(status)}  "
            f"{C_CYAN}execQty={exec_qty}{RESET}  "
            f"{C_CYAN}avgPrice={avg_price}{RESET}"
        )
        logger.info("Poll %d: orderId=%s status=%s execQty=%s", i, result.order_id, status, exec_qty)

        if status in terminal_states:
            if status == "FILLED":
                print(success(f"Order FILLED at avgPrice={avg_price}"))
            else:
                print(warn(f"Order ended with status {status}"))
            return 0

    print(warn("Polling timeout reached. Order may still be open."))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: account
# ---------------------------------------------------------------------------

def _cmd_account(args: argparse.Namespace) -> int:
    print(banner())
    api_key, api_secret = _resolve_credentials(args)
    client = BinanceClient(api_key=api_key, api_secret=api_secret, base_url=args.base_url)

    print(info("Fetching account info…"))
    try:
        data = client.get_account()
    except (BinanceAPIError, NetworkError) as exc:
        print(error(str(exc)))
        return 1

    assets = [a for a in data.get("assets", []) if float(a.get("walletBalance", 0)) > 0]

    if not assets:
        print(warn("No assets with non-zero balance found."))
        return 0

    rows = [(a["asset"], f"wallet={a['walletBalance']}  unrealisedPnl={a.get('unrealizedProfit','0')}") for a in assets]
    print(section_header("Account Balances"))
    print(kv_table(rows))
    return 0


# ---------------------------------------------------------------------------
# Interactive mode
# ---------------------------------------------------------------------------

def _prompt(prompt_text: str, default: str = "") -> str:
    default_hint = f" [{default}]" if default else ""
    try:
        val = input(f"  {C_CYAN}>{RESET} {prompt_text}{C_GREY}{default_hint}{RESET}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.")
        sys.exit(0)
    return val or default


def _interactive_mode(args: argparse.Namespace) -> int:
    print(banner())
    print(info("Interactive mode — press Ctrl+C to exit at any time.\n"))

    api_key, api_secret = _resolve_credentials(args)
    client = BinanceClient(api_key=api_key, api_secret=api_secret, base_url=args.base_url)

    symbol = _prompt("Symbol (e.g. BTCUSDT)", "BTCUSDT").upper()

    print(f"\n  {C_GREY}Side options:{RESET} BUY  SELL")
    side = _prompt("Side", "BUY").upper()

    print(f"\n  {C_GREY}Type options:{RESET} MARKET  LIMIT  STOP_MARKET")
    order_type = _prompt("Order type", "MARKET").upper()

    quantity_str = _prompt("Quantity", "0.001")
    price_str = stop_price_str = None

    if order_type == "LIMIT":
        price_str = _prompt("Limit price")
    elif order_type == "STOP_MARKET":
        stop_price_str = _prompt("Stop trigger price")

    print()
    result = place_order(
        client,
        symbol=symbol,
        side=side,
        order_type=order_type,
        quantity=quantity_str,
        price=price_str,
        stop_price=stop_price_str,
    )
    return 0 if result.ok else 1


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def _add_common_args(parser: argparse.ArgumentParser) -> None:
    creds = parser.add_argument_group("credentials")
    creds.add_argument("--api-key", metavar="KEY", help="Binance API key (overrides env var)")
    creds.add_argument("--api-secret", metavar="SECRET", help="Binance API secret (overrides env var)")
    creds.add_argument(
        "--base-url",
        default="https://testnet.binancefuture.com",
        metavar="URL",
        help="Binance Futures base URL (default: testnet)",
    )


def _add_order_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--symbol",   required=True,  metavar="SYM",  help="Trading pair, e.g. BTCUSDT")
    parser.add_argument("--side",     required=True,  choices=["BUY", "SELL"], metavar="SIDE")
    parser.add_argument("--type",     required=True,  choices=["MARKET", "LIMIT", "STOP_MARKET"], metavar="TYPE")
    parser.add_argument("--quantity", required=True,  type=float, metavar="QTY")
    parser.add_argument("--price",    default=None,   type=float, metavar="PRICE", help="Required for LIMIT orders")
    parser.add_argument("--stop-price", dest="stop_price", default=None, type=float, metavar="STOP",
                        help="Required for STOP_MARKET orders")
    parser.add_argument("--time-in-force", dest="time_in_force", default="GTC",
                        choices=["GTC", "IOC", "FOK"], metavar="TIF",
                        help="Time-in-force for LIMIT orders (default: GTC)")


def _build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="trading-bot",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_args(root)
    root.add_argument("--interactive", "-i", action="store_true", help="Launch interactive guided mode")

    sub = root.add_subparsers(dest="command", title="subcommands")

    # ── order ──────────────────────────────────────────────────────────────
    p_order = sub.add_parser("order", help="Place a single order")
    _add_common_args(p_order)
    _add_order_args(p_order)

    # ── watch ──────────────────────────────────────────────────────────────
    p_watch = sub.add_parser("watch", help="Place an order and watch until filled")
    _add_common_args(p_watch)
    _add_order_args(p_watch)
    p_watch.add_argument("--interval", type=int, default=3, metavar="SEC",
                         help="Poll interval in seconds (default: 3)")
    p_watch.add_argument("--max-polls", dest="max_polls", type=int, default=20, metavar="N",
                         help="Maximum number of status polls (default: 20)")

    # ── account ────────────────────────────────────────────────────────────
    p_acct = sub.add_parser("account", help="Show account balances")
    _add_common_args(p_acct)

    # ── twap ───────────────────────────────────────────────────────────────
    p_twap = sub.add_parser("twap", help="Execute a TWAP order (time-weighted sliced execution)")
    _add_common_args(p_twap)
    p_twap.add_argument("--symbol",   required=True, metavar="SYM")
    p_twap.add_argument("--side",     required=True, choices=["BUY", "SELL"])
    p_twap.add_argument("--quantity", required=True, type=float, metavar="QTY",
                        help="Total quantity to execute across all slices")
    p_twap.add_argument("--slices",   required=True, type=int, metavar="N",
                        help="Number of child orders (min 2)")
    p_twap.add_argument("--interval", required=True, type=float, metavar="SEC",
                        help="Seconds between each slice")
    p_twap.add_argument("--dry-run",  dest="dry_run", action="store_true",
                        help="Simulate without placing real orders")

    # ── dashboard ──────────────────────────────────────────────────────────
    p_dash = sub.add_parser("dashboard", help="Launch live terminal dashboard (curses UI)")
    _add_common_args(p_dash)
    p_dash.add_argument("--symbol", default="BTCUSDT", metavar="SYM",
                        help="Symbol to stream (default: BTCUSDT)")

    return root


# ---------------------------------------------------------------------------
# Subcommand handlers for new commands
# ---------------------------------------------------------------------------

def _cmd_twap(args: argparse.Namespace) -> int:
    print(banner())
    api_key, api_secret = _resolve_credentials(args)
    client = BinanceClient(api_key=api_key, api_secret=api_secret, base_url=args.base_url)
    result = run_twap(
        client,
        symbol=args.symbol,
        side=args.side,
        total_quantity=args.quantity,
        slices=args.slices,
        interval=args.interval,
        dry_run=args.dry_run,
    )
    return 0 if (result and result.slices_failed == 0) else 1


def _cmd_dashboard(args: argparse.Namespace) -> int:
    api_key, api_secret = _resolve_credentials(args)
    client = BinanceClient(api_key=api_key, api_secret=api_secret, base_url=args.base_url)
    from bot.dashboard import run_dashboard
    run_dashboard(client, symbol=args.symbol)
    return 0


# ---------------------------------------------------------------------------
# Entry-point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    logger.info("CLI started | command=%s", args.command or ("interactive" if args.interactive else "none"))

    if args.command == "order":
        sys.exit(_cmd_order(args))
    elif args.command == "watch":
        sys.exit(_cmd_watch(args))
    elif args.command == "account":
        sys.exit(_cmd_account(args))
    elif args.command == "twap":
        sys.exit(_cmd_twap(args))
    elif args.command == "dashboard":
        sys.exit(_cmd_dashboard(args))
    elif args.interactive or args.command is None:
        sys.exit(_interactive_mode(args))
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
