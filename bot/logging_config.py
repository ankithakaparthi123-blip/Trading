"""Structured logging — rotating daily file (DEBUG) + coloured console (INFO+)."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler


class _ColourFormatter(logging.Formatter):
    """Console formatter with ANSI colour by log level."""

    _LEVEL_COLOURS = {
        logging.DEBUG:    "\033[38;2;130;130;140m",   # grey
        logging.INFO:     "\033[38;2;100;180;255m",   # blue
        logging.WARNING:  "\033[38;2;255;160;60m",    # orange
        logging.ERROR:    "\033[38;2;255;90;90m",     # red
        logging.CRITICAL: "\033[38;2;255;90;90;1m",  # bold red
    }
    _RESET = "\033[0m"
    _DIM = "\033[2m"
    _BOLD = "\033[1m"

    def format(self, record: logging.LogRecord) -> str:
        colour = self._LEVEL_COLOURS.get(record.levelno, "")
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        level = f"{colour}{record.levelname:<8}{self._RESET}"
        name = f"{self._DIM}{record.name}{self._RESET}"
        msg = super().format(record)
        # strip the default formatting — we rebuild it
        msg = record.getMessage()
        return f"  {self._DIM}{ts}{self._RESET}  {level}  {name}  {msg}"


def setup_logging(log_dir: str = "logs") -> logging.Logger:
    """
    Configure logging.

    - File handler: DEBUG, plain text, daily rotation, 30-day retention.
    - Console handler: INFO+, ANSI colour.
    """
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "trading_bot.log")

    logger = logging.getLogger("trading_bot")
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)

    # ── File handler ───────────────────────────────────────────────────────
    file_fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = TimedRotatingFileHandler(
        log_path, when="midnight", backupCount=30, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(file_fmt)

    # ── Console handler ────────────────────────────────────────────────────
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(_ColourFormatter())

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    logger.info("Session started — log: %s", log_path)
    return logger
