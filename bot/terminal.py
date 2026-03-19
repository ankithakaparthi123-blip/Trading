"""
Zero-dependency terminal UI library.

Provides ANSI colour, Unicode box-drawing, and formatted output helpers
that work on any POSIX terminal (and Windows 10+ with VT mode enabled).
"""

from __future__ import annotations

import os
import sys
from typing import Sequence

# ---------------------------------------------------------------------------
# ANSI escape helpers
# ---------------------------------------------------------------------------

_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_ITALIC = "\033[3m"


def _fg(r: int, g: int, b: int) -> str:
    return f"\033[38;2;{r};{g};{b}m"


def _bg(r: int, g: int, b: int) -> str:
    return f"\033[48;2;{r};{g};{b}m"


# Palette
C_GOLD = _fg(255, 200, 80)
C_GREEN = _fg(80, 220, 120)
C_RED = _fg(255, 90, 90)
C_BLUE = _fg(100, 180, 255)
C_CYAN = _fg(80, 220, 200)
C_WHITE = _fg(230, 230, 230)
C_GREY = _fg(130, 130, 140)
C_ORANGE = _fg(255, 160, 60)
C_PURPLE = _fg(180, 130, 255)

BG_DARK = _bg(14, 16, 22)
BG_CARD = _bg(22, 26, 36)
BG_HEADER = _bg(10, 12, 18)

RESET = _RESET
BOLD = _BOLD
DIM = _DIM


def supports_color() -> bool:
    """Return True if the terminal likely supports ANSI colour."""
    if os.environ.get("NO_COLOR"):
        return False
    if not hasattr(sys.stdout, "isatty"):
        return False
    return sys.stdout.isatty() or os.environ.get("FORCE_COLOR") is not None


def strip_ansi(text: str) -> str:
    """Remove all ANSI escape sequences from *text*."""
    import re
    return re.sub(r"\033\[[^m]*m", "", text)


def visible_len(text: str) -> int:
    """Return the printable character width of *text* (ignoring ANSI codes)."""
    return len(strip_ansi(text))


# ---------------------------------------------------------------------------
# Box-drawing characters
# ---------------------------------------------------------------------------

BOX = {
    "tl": "╔", "tr": "╗", "bl": "╚", "br": "╝",
    "h":  "═", "v":  "║",
    "ml": "╠", "mr": "╣", "mt": "╦", "mb": "╩", "cx": "╬",
    # thin variants
    "tl1": "┌", "tr1": "┐", "bl1": "└", "br1": "┘",
    "h1": "─", "v1": "│",
    "ml1": "├", "mr1": "┤",
}


# ---------------------------------------------------------------------------
# High-level UI helpers
# ---------------------------------------------------------------------------

def _w() -> int:
    """Terminal width, capped at 100."""
    try:
        return min(os.get_terminal_size().columns, 100)
    except OSError:
        return 88


def banner() -> str:
    """Return the application banner string."""
    w = _w()
    lines = [
        f"{BG_HEADER}{C_GOLD}{BOLD}",
        "╔" + "═" * (w - 2) + "╗",
        "║" + " " * (w - 2) + "║",
        "║" + _center("⚡  BINANCE FUTURES TESTNET TRADING BOT  ⚡", w - 2) + "║",
        "║" + _center("USDT-M Perpetuals  ·  v2.0.0", w - 2) + "║",
        "║" + " " * (w - 2) + "║",
        "╚" + "═" * (w - 2) + "╝",
        RESET,
    ]
    return "\n".join(lines)


def _center(text: str, width: int) -> str:
    vl = visible_len(text)
    pad = max(0, width - vl)
    left = pad // 2
    right = pad - left
    return " " * left + text + " " * right


def section_header(title: str) -> str:
    w = _w()
    bar = f"{C_GOLD}{BOLD}{'─' * w}{RESET}"
    label = f"{C_GOLD}{BOLD}  ▶  {title.upper()}{RESET}"
    return f"\n{bar}\n{label}\n{bar}"


def kv_table(rows: Sequence[tuple[str, str]], title: str = "") -> str:
    """Render a two-column key-value table with box borders."""
    w = _w()
    col1 = max(len(k) for k, _ in rows) + 2
    col2 = w - col1 - 5

    out: list[str] = []
    if title:
        out.append(f"\n{C_GOLD}{BOLD}  {title}{RESET}")

    top = f"{C_GREY}┌{'─' * (col1 + 1)}┬{'─' * (col2 + 1)}┐{RESET}"
    mid = f"{C_GREY}├{'─' * (col1 + 1)}┼{'─' * (col2 + 1)}┤{RESET}"
    bot = f"{C_GREY}└{'─' * (col1 + 1)}┴{'─' * (col2 + 1)}┘{RESET}"

    out.append(top)
    for i, (k, v) in enumerate(rows):
        key_str = f"{C_GREY}│{RESET} {C_CYAN}{k:<{col1}}{RESET} {C_GREY}│{RESET} "
        val_str = f"{C_WHITE}{v}{RESET}"
        padding = " " * max(0, col2 - visible_len(val_str))
        row = f"{key_str}{val_str}{padding} {C_GREY}│{RESET}"
        out.append(row)
        if i < len(rows) - 1:
            out.append(mid)
    out.append(bot)
    return "\n".join(out)


def status_badge(status: str) -> str:
    """Colour-coded order status badge."""
    mapping = {
        "FILLED":            (C_GREEN, "✔ FILLED"),
        "NEW":               (C_BLUE, "◉ NEW"),
        "PARTIALLY_FILLED":  (C_ORANGE, "◑ PARTIALLY FILLED"),
        "CANCELED":          (C_RED, "✖ CANCELED"),
        "REJECTED":          (C_RED, "✖ REJECTED"),
        "EXPIRED":           (C_GREY, "◌ EXPIRED"),
    }
    colour, label = mapping.get(status.upper(), (C_WHITE, status))
    return f"{colour}{BOLD}{label}{RESET}"


def success(msg: str) -> str:
    return f"\n{C_GREEN}{BOLD}  ✔  {msg}{RESET}\n"


def error(msg: str) -> str:
    return f"\n{C_RED}{BOLD}  ✖  {msg}{RESET}\n"


def warn(msg: str) -> str:
    return f"\n{C_ORANGE}{BOLD}  ⚠  {msg}{RESET}\n"


def info(msg: str) -> str:
    return f"{C_BLUE}  ·  {msg}{RESET}"


def spinner_frames() -> list[str]:
    return ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


def print_spinner(message: str) -> None:
    """Print a one-shot spinner line (no loop — just decoration)."""
    print(f"  {C_GOLD}⟳{RESET}  {C_WHITE}{message}…{RESET}")
