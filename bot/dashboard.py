"""
Live terminal dashboard — stdlib curses, zero external dependencies.

Layout (80×24 minimum):
┌─────────────────────────────────────────────────────────────────────────────┐
│  ⚡ TRADING BOT DASHBOARD   BTCUSDT   $84,231.50 ▲ +1.24%   [q]uit [o]rder │
├──────────────────┬──────────────────┬──────────────────────────────────────┤
│   MARKET PRICE   │   OPEN ORDERS    │           ORDER BOOK                  │
│                  │                  │   ASK                       BID       │
│   $84,231.50     │  #4751  LIMIT... │   84,350.00  0.412        83,950.00  │
│   High: 84,500   │  #4752  STOP...  │   84,340.00  0.881        83,940.00  │
│   Low:  83,100   │                  │   84,330.00  1.230        83,930.00  │
├──────────────────┴──────────────────┴──────────────────────────────────────┤
│                          QUICK ORDER                                         │
│  Symbol [BTCUSDT] Side [BUY] Type [MARKET] Qty [0.001] Price [      ]      │
│                              [PLACE ORDER]                                   │
├─────────────────────────────────────────────────────────────────────────────┤
│  LOG:  09:58:01 Order 4751823901 FILLED @ 84,231.50                         │
└─────────────────────────────────────────────────────────────────────────────┘

Controls: Tab to cycle fields, Enter to submit, q to quit.
"""

from __future__ import annotations

import curses
import json
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from bot.client import BinanceClient, BinanceAPIError, NetworkError
from bot.logging_config import setup_logging
from bot.validators import validate_order, ValidationError

logger = setup_logging()

# ── Binance public WebSocket endpoint (no auth needed for market data) ────────
_WS_HOST = "stream.binancefuture.com"
_WS_PORT = 443
_RECONNECT_DELAY = 3.0


# ---------------------------------------------------------------------------
# Shared state (thread-safe via GIL on CPython for simple assignments)
# ---------------------------------------------------------------------------

@dataclass
class MarketState:
    symbol: str = "BTCUSDT"
    last_price: float = 0.0
    price_change_pct: float = 0.0
    high_24h: float = 0.0
    low_24h: float = 0.0
    volume_24h: float = 0.0
    direction: str = "="          # "▲", "▼", "="
    asks: list[tuple[float, float]] = field(default_factory=list)   # [(price, qty)]
    bids: list[tuple[float, float]] = field(default_factory=list)
    connected: bool = False
    last_update: float = 0.0


@dataclass
class AppState:
    market: MarketState = field(default_factory=MarketState)
    open_orders: list[dict[str, Any]] = field(default_factory=list)
    log_lines: deque = field(default_factory=lambda: deque(maxlen=5))
    running: bool = True
    # Quick-order form fields
    form_symbol: str = "BTCUSDT"
    form_side: str = "BUY"
    form_type: str = "MARKET"
    form_qty: str = "0.001"
    form_price: str = ""
    form_focus: int = 0           # 0-4 = form fields, 5 = submit button
    form_error: str = ""
    form_success: str = ""


# ---------------------------------------------------------------------------
# WebSocket price streamer (stdlib only)
# ---------------------------------------------------------------------------

class _WebSocketClient:
    """Minimal WebSocket client (RFC 6455) using stdlib ssl + socket."""

    def __init__(self, host: str, port: int, path: str) -> None:
        self.host = host
        self.port = port
        self.path = path
        self._sock: Optional[ssl.SSLSocket] = None

    def connect(self) -> None:
        ctx = ssl.create_default_context()
        raw = socket.create_connection((self.host, self.port), timeout=10)
        self._sock = ctx.wrap_socket(raw, server_hostname=self.host)
        # Send HTTP upgrade handshake
        key = "dGhlIHNhbXBsZSBub25jZQ=="  # static test key — fine for non-secure testnet
        handshake = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(handshake.encode())
        # Read HTTP response headers
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += self._sock.recv(1024)
        if b"101" not in resp:
            raise ConnectionError(f"WebSocket upgrade failed: {resp[:200]}")

    def recv_frame(self) -> Optional[bytes]:
        """Read one WebSocket text frame. Returns None on close frame."""
        if not self._sock:
            return None
        try:
            header = self._recv_exact(2)
            if not header:
                return None
            fin_opcode = header[0]
            opcode = fin_opcode & 0x0F
            if opcode == 0x8:   # close frame
                return None
            if opcode not in (0x1, 0x2, 0x0):  # text, binary, continuation
                return None
            payload_len = header[1] & 0x7F
            if payload_len == 126:
                ext = self._recv_exact(2)
                payload_len = int.from_bytes(ext, "big")
            elif payload_len == 127:
                ext = self._recv_exact(8)
                payload_len = int.from_bytes(ext, "big")
            return self._recv_exact(payload_len)
        except (OSError, ssl.SSLError):
            return None

    def _recv_exact(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self._sock.recv(n - len(data))  # type: ignore[union-attr]
            if not chunk:
                raise ConnectionError("Socket closed unexpectedly")
            data += chunk
        return data

    def close(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def _stream_worker(state: AppState, symbol: str) -> None:
    """
    Background thread: subscribe to Binance combined stream
    (miniTicker + depth5) and update AppState.market in place.
    """
    sym = symbol.lower()
    path = f"/stream?streams={sym}@miniTicker/{sym}@depth5@100ms"

    while state.running:
        ws = _WebSocketClient(_WS_HOST, _WS_PORT, path)
        try:
            ws.connect()
            state.market.connected = True
            logger.debug("WebSocket connected to %s%s", _WS_HOST, path)

            while state.running:
                raw = ws.recv_frame()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                data = msg.get("data", {})
                stream = msg.get("stream", "")
                m = state.market

                if "miniTicker" in stream:
                    prev = m.last_price
                    m.last_price = float(data.get("c", m.last_price))
                    m.high_24h = float(data.get("h", m.high_24h))
                    m.low_24h = float(data.get("l", m.low_24h))
                    m.volume_24h = float(data.get("v", m.volume_24h))
                    pct = data.get("P")
                    if pct:
                        m.price_change_pct = float(pct)
                    if m.last_price > prev:
                        m.direction = "▲"
                    elif m.last_price < prev:
                        m.direction = "▼"
                    m.last_update = time.time()

                elif "depth5" in stream:
                    m.asks = [(float(p), float(q)) for p, q in data.get("a", [])]
                    m.bids = [(float(p), float(q)) for p, q in data.get("b", [])]

        except Exception as exc:  # noqa: BLE001
            logger.warning("WebSocket error: %s — reconnecting in %.0fs", exc, _RECONNECT_DELAY)
            state.market.connected = False
        finally:
            ws.close()

        if state.running:
            time.sleep(_RECONNECT_DELAY)


def _orders_worker(state: AppState, client: BinanceClient) -> None:
    """Periodically refresh open orders list."""
    while state.running:
        try:
            orders = client.get_open_orders(state.market.symbol)
            state.open_orders = orders[:8]  # cap for display
        except Exception:  # noqa: BLE001
            pass
        time.sleep(5)


# ---------------------------------------------------------------------------
# Curses dashboard renderer
# ---------------------------------------------------------------------------

# Colour pair indices
_CP_GOLD = 1
_CP_GREEN = 2
_CP_RED = 3
_CP_CYAN = 4
_CP_GREY = 5
_CP_WHITE = 6
_CP_ORANGE = 7
_CP_BG = 8


def _init_colours() -> None:
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(_CP_GOLD,   220, -1)   # bright yellow
    curses.init_pair(_CP_GREEN,  82,  -1)   # bright green
    curses.init_pair(_CP_RED,    196, -1)   # bright red
    curses.init_pair(_CP_CYAN,   51,  -1)   # cyan
    curses.init_pair(_CP_GREY,   240, -1)   # dark grey
    curses.init_pair(_CP_WHITE,  255, -1)   # white
    curses.init_pair(_CP_ORANGE, 214, -1)   # orange
    curses.init_pair(_CP_BG,     234, -1)   # very dark background


def _safe_addstr(win: "curses.window", y: int, x: int, text: str, attr: int = 0) -> None:
    """addstr that silently ignores out-of-bounds errors."""
    try:
        win.addstr(y, x, text, attr)
    except curses.error:
        pass


def _draw_box(win: "curses.window", y: int, x: int, h: int, w: int, colour: int = 0) -> None:
    attr = curses.color_pair(colour) if colour else 0
    _safe_addstr(win, y,     x,     "┌" + "─" * (w - 2) + "┐", attr)
    _safe_addstr(win, y + h, x,     "└" + "─" * (w - 2) + "┘", attr)
    for row in range(y + 1, y + h):
        _safe_addstr(win, row, x,         "│", attr)
        _safe_addstr(win, row, x + w - 1, "│", attr)


def _render(stdscr: "curses.window", state: AppState, client: BinanceClient) -> None:
    """Main render loop — redraws the entire screen each tick."""
    _init_colours()
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)

    FORM_FIELDS = ["form_symbol", "form_side", "form_type", "form_qty", "form_price"]
    FORM_LABELS = ["Symbol", "Side", "Type", "Qty", "Price"]

    while state.running:
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        if h < 20 or w < 70:
            _safe_addstr(stdscr, 0, 0, "Terminal too small. Resize to at least 70×20.", curses.A_BOLD)
            stdscr.refresh()
            time.sleep(0.2)
            continue

        m = state.market
        gold  = curses.color_pair(_CP_GOLD)  | curses.A_BOLD
        green = curses.color_pair(_CP_GREEN) | curses.A_BOLD
        red   = curses.color_pair(_CP_RED)   | curses.A_BOLD
        cyan  = curses.color_pair(_CP_CYAN)
        grey  = curses.color_pair(_CP_GREY)
        white = curses.color_pair(_CP_WHITE)
        orange = curses.color_pair(_CP_ORANGE)

        # ── Header bar ────────────────────────────────────────────────────
        header = f" ⚡ TRADING BOT  {m.symbol}  "
        _safe_addstr(stdscr, 0, 0, "─" * w, grey)
        _safe_addstr(stdscr, 0, 0, header, gold)

        if m.last_price:
            price_str = f"${m.last_price:,.2f} "
            dir_colour = green if m.direction == "▲" else (red if m.direction == "▼" else white)
            col = len(header)
            _safe_addstr(stdscr, 0, col, m.direction + " ", dir_colour)
            _safe_addstr(stdscr, 0, col + 2, price_str, dir_colour)
            pct = m.price_change_pct
            pct_colour = green if pct >= 0 else red
            _safe_addstr(stdscr, 0, col + 2 + len(price_str),
                         f"{pct:+.2f}%", pct_colour)

        conn_str = " ◉ LIVE " if m.connected else " ○ OFF  "
        conn_col = green if m.connected else red
        _safe_addstr(stdscr, 0, w - 20, conn_str, conn_col)
        _safe_addstr(stdscr, 0, w - 10, "[q]uit ", grey)

        # ── Row layout ────────────────────────────────────────────────────
        panel_top = 1
        panel_h   = min(10, (h - 8) // 2)
        book_w    = min(42, w // 2)
        left_w    = w - book_w - 1

        # ── Price panel (left) ────────────────────────────────────────────
        row = panel_top + 1
        _safe_addstr(stdscr, panel_top, 0, " MARKET PRICE ", gold)
        if m.last_price:
            _safe_addstr(stdscr, row, 2, f"${m.last_price:>14,.2f}", dir_colour if m.direction != "=" else white)
            _safe_addstr(stdscr, row + 1, 2, f"24h High: ${m.high_24h:,.2f}", green)
            _safe_addstr(stdscr, row + 2, 2, f"24h Low:  ${m.low_24h:,.2f}", red)
            _safe_addstr(stdscr, row + 3, 2, f"Volume:   {m.volume_24h:,.2f}", grey)
            age = time.time() - m.last_update
            _safe_addstr(stdscr, row + 4, 2, f"Updated:  {age:.1f}s ago", grey)
        else:
            _safe_addstr(stdscr, row, 2, "Connecting…", grey)

        # ── Open orders panel (middle) ─────────────────────────────────────
        mid_x = left_w // 2
        _safe_addstr(stdscr, panel_top, mid_x, " OPEN ORDERS ", gold)
        if state.open_orders:
            for idx, o in enumerate(state.open_orders[:panel_h]):
                oid = str(o.get("orderId", ""))[-6:]
                otype = o.get("type", "")[:6]
                oside = o.get("side", "")[:4]
                oprice = o.get("price", "0")
                side_c = green if oside == "BUY" else red
                _safe_addstr(stdscr, panel_top + 1 + idx, mid_x + 1,
                             f"#{oid} ", grey)
                _safe_addstr(stdscr, panel_top + 1 + idx, mid_x + 8,
                             f"{oside:<4} ", side_c)
                _safe_addstr(stdscr, panel_top + 1 + idx, mid_x + 13,
                             f"{otype:<6} @{float(oprice):,.0f}", cyan)
        else:
            _safe_addstr(stdscr, panel_top + 1, mid_x + 1, "No open orders", grey)

        # ── Order book (right) ─────────────────────────────────────────────
        bk_x = w - book_w
        _safe_addstr(stdscr, panel_top, bk_x, " ORDER BOOK ", gold)
        _safe_addstr(stdscr, panel_top + 1, bk_x,
                     f"{'ASK PRICE':>12}  {'QTY':>8}  │  {'BID PRICE':<12}  {'QTY':<8}", grey)

        asks = sorted(m.asks)[:panel_h]   # ascending — lowest ask first
        bids = sorted(m.bids, reverse=True)[:panel_h]  # descending

        for i in range(max(len(asks), len(bids))):
            row_y = panel_top + 2 + i
            if row_y >= h - 8:
                break
            if i < len(asks):
                ap, aq = asks[i]
                _safe_addstr(stdscr, row_y, bk_x, f"{ap:>12,.2f}  {aq:>8.4f}", red)
            _safe_addstr(stdscr, row_y, bk_x + 22, " │ ", grey)
            if i < len(bids):
                bp, bq = bids[i]
                _safe_addstr(stdscr, row_y, bk_x + 25, f"{bp:<12,.2f}  {bq:<8.4f}", green)

        # ── Divider ───────────────────────────────────────────────────────
        sep_y = panel_top + panel_h + 2
        _safe_addstr(stdscr, sep_y, 0, "─" * w, grey)

        # ── Quick-order form ──────────────────────────────────────────────
        form_y = sep_y + 1
        _safe_addstr(stdscr, form_y, 0, " QUICK ORDER ", gold)
        form_y += 1

        field_values = [
            getattr(state, f) for f in FORM_FIELDS
        ]
        col = 1
        for fi, (label, val) in enumerate(zip(FORM_LABELS, field_values)):
            is_focused = (state.form_focus == fi)
            bracket_attr = gold if is_focused else grey
            val_attr = (curses.color_pair(_CP_WHITE) | curses.A_REVERSE) if is_focused else cyan
            _safe_addstr(stdscr, form_y, col, f"{label}:", grey)
            col += len(label) + 1
            _safe_addstr(stdscr, form_y, col, "[", bracket_attr)
            display_val = (val or " " * 8).ljust(max(8, len(val) + 1))[:12]
            _safe_addstr(stdscr, form_y, col + 1, display_val, val_attr)
            _safe_addstr(stdscr, form_y, col + 1 + len(display_val), "]", bracket_attr)
            col += len(display_val) + 3

        # Submit button
        btn_y = form_y + 1
        btn_attr = (curses.color_pair(_CP_GOLD) | curses.A_BOLD | curses.A_REVERSE) \
            if state.form_focus == 5 else (curses.color_pair(_CP_GOLD) | curses.A_BOLD)
        _safe_addstr(stdscr, btn_y, (w - 20) // 2, "[ PLACE ORDER ]", btn_attr)

        # Form feedback
        if state.form_error:
            _safe_addstr(stdscr, btn_y + 1, 2, f"✖ {state.form_error[:w-4]}", red)
        elif state.form_success:
            _safe_addstr(stdscr, btn_y + 1, 2, f"✔ {state.form_success[:w-4]}", green)

        # ── Log strip ─────────────────────────────────────────────────────
        log_y = h - len(state.log_lines) - 2
        _safe_addstr(stdscr, log_y - 1, 0, "─" * w, grey)
        _safe_addstr(stdscr, log_y - 1, 1, " ACTIVITY LOG ", gold)
        for i, line in enumerate(state.log_lines):
            _safe_addstr(stdscr, log_y + i, 2, line[:w - 3], grey)

        stdscr.refresh()

        # ── Input handling ────────────────────────────────────────────────
        try:
            ch = stdscr.getch()
        except curses.error:
            ch = -1

        if ch == ord('q') or ch == ord('Q'):
            state.running = False
            break

        elif ch == 9:  # Tab — cycle fields
            state.form_focus = (state.form_focus + 1) % 6
            state.form_error = ""
            state.form_success = ""

        elif ch == curses.KEY_BTAB:  # Shift+Tab
            state.form_focus = (state.form_focus - 1) % 6

        elif ch == curses.KEY_UP:
            _cycle_field(state, +1)

        elif ch == curses.KEY_DOWN:
            _cycle_field(state, -1)

        elif ch in (curses.KEY_ENTER, 10, 13):
            if state.form_focus == 5:
                _submit_order(state, client)
            else:
                state.form_focus = (state.form_focus + 1) % 6

        elif ch == curses.KEY_BACKSPACE or ch == 127:
            _edit_field(state, None)  # backspace

        elif 32 <= ch <= 126:
            _edit_field(state, chr(ch))

        time.sleep(0.05)  # ~20 FPS


def _cycle_field(state: AppState, direction: int) -> None:
    """Cycle through allowed values for enum-type fields."""
    cycles = {
        "form_side": ["BUY", "SELL"],
        "form_type": ["MARKET", "LIMIT", "STOP_MARKET"],
    }
    fields = ["form_symbol", "form_side", "form_type", "form_qty", "form_price"]
    fname = fields[state.form_focus] if state.form_focus < len(fields) else None
    if fname and fname in cycles:
        opts = cycles[fname]
        cur = getattr(state, fname)
        idx = opts.index(cur) if cur in opts else 0
        setattr(state, fname, opts[(idx + direction) % len(opts)])


def _edit_field(state: AppState, char: Optional[str]) -> None:
    """Handle character input / backspace for free-text fields."""
    editable = {0: "form_symbol", 3: "form_qty", 4: "form_price"}
    fname = editable.get(state.form_focus)
    if not fname:
        return
    cur = getattr(state, fname)
    if char is None:  # backspace
        setattr(state, fname, cur[:-1])
    else:
        if len(cur) < 16:
            setattr(state, fname, cur + char)


def _submit_order(state: AppState, client: BinanceClient) -> None:
    """Validate and place the quick-order form's order."""
    state.form_error = ""
    state.form_success = ""
    try:
        params = validate_order(
            symbol=state.form_symbol,
            side=state.form_side,
            order_type=state.form_type,
            quantity=state.form_qty,
            price=state.form_price if state.form_price else None,
        )
    except ValidationError as exc:
        state.form_error = f"{exc.field}: {exc.reason}"
        return

    try:
        data = client.place_order(
            symbol=params.symbol,
            side=params.side,
            order_type=params.order_type,
            quantity=params.quantity,
            price=params.price,
        )
        oid = data.get("orderId")
        status = data.get("status", "")
        avg = data.get("avgPrice", "0")
        state.form_success = f"#{oid} {status} @ {float(avg):.2f}"
        ts = time.strftime("%H:%M:%S")
        state.log_lines.append(
            f"{ts}  Order #{oid}  {params.side} {params.order_type}  "
            f"{params.quantity} {params.symbol}  → {status}"
        )
        logger.info("Dashboard order: orderId=%s status=%s", oid, status)
    except (BinanceAPIError, NetworkError) as exc:
        state.form_error = str(exc)[:60]
        logger.error("Dashboard order error: %s", exc)


# ---------------------------------------------------------------------------
# Public entry-point
# ---------------------------------------------------------------------------

def run_dashboard(client: BinanceClient, symbol: str = "BTCUSDT") -> None:
    """
    Launch the live terminal dashboard.

    Starts background threads for WebSocket market data and open-order
    polling, then hands control to the curses render loop.
    """
    state = AppState()
    state.market.symbol = symbol.upper()
    state.form_symbol = symbol.upper()

    # Start background threads
    ws_thread = threading.Thread(
        target=_stream_worker, args=(state, symbol), daemon=True, name="ws-stream"
    )
    orders_thread = threading.Thread(
        target=_orders_worker, args=(state, client), daemon=True, name="orders-poll"
    )
    ws_thread.start()
    orders_thread.start()

    try:
        curses.wrapper(_render, state, client)
    except KeyboardInterrupt:
        pass
    finally:
        state.running = False

    print("\nDashboard closed.")
