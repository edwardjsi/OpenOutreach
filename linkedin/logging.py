# linkedin/logging.py
"""Centralized logging configuration with colored output and startup banner."""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from termcolor import colored

# Log timestamps are display-only; the daemon's scheduling still uses Django's
# configured timezone. Indian local time was requested for log readability.
try:
    LOG_TIMEZONE = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    # Minimal images without the system tz database: fixed IST offset.
    LOG_TIMEZONE = timezone(timedelta(hours=5, minutes=30))

# ── Banner ──────────────────────────────────────────────────────────

BANNER = r"""
   ___                   ___        _                      _
  / _ \ _ __   ___ _ __ / _ \ _   _| |_ _ __ ___  __ _  ___| |__
 | | | | '_ \ / _ \ '_ \ | | | | | | __| '__/ _ \/ _` |/ __| '_ \
 | |_| | |_) |  __/ | | | |_| | |_| | |_| | |  __/ (_| | (__| | | |
  \___/| .__/ \___|_| |_|\___/ \__,_|\__|_|  \___|\__,_|\___|_| |_|
       |_|
"""


def print_banner():
    """Print the OpenOutreach startup banner in bold cyan."""
    sys.stdout.write(colored(BANNER, "cyan", attrs=["bold"]))
    sys.stdout.write("\n")
    sys.stdout.flush()


# ── Colored formatter ───────────────────────────────────────────────

_LEVEL_COLORS = {
    logging.DEBUG: ("dark_grey", []),
    logging.INFO: (None, []),
    logging.WARNING: ("yellow", ["bold"]),
    logging.ERROR: ("red", ["bold"]),
    logging.CRITICAL: ("red", ["bold", "underline"]),
}

_LEVEL_LABELS = {
    logging.DEBUG: "DBG",
    logging.INFO: "INF",
    logging.WARNING: "WRN",
    logging.ERROR: "ERR",
    logging.CRITICAL: "CRT",
}


_runtime_deadline_epoch: float | None = None


def set_runtime_countdown(seconds: float | None) -> None:
    """Show a daemon-stop countdown in every log line (``None`` disables it)."""
    global _runtime_deadline_epoch
    if seconds is None or seconds == float("inf"):
        _runtime_deadline_epoch = None
    else:
        _runtime_deadline_epoch = time.time() + max(seconds, 0.0)


def clear_runtime_countdown() -> None:
    """Remove the daemon-stop countdown from the log prefix."""
    set_runtime_countdown(None)


class ColoredFormatter(logging.Formatter):
    """Compact colored formatter: ``[LVL] YYYY-MM-DD HH:MM:SS IST [HH:MM:SS left] message``."""

    @staticmethod
    def _timestamp(record: logging.LogRecord) -> str:
        return datetime.fromtimestamp(record.created, tz=LOG_TIMEZONE).strftime(
            "%Y-%m-%d %H:%M:%S IST",
        )

    @staticmethod
    def _countdown(record: logging.LogRecord) -> str:
        if _runtime_deadline_epoch is None:
            return ""
        remaining = max(int(_runtime_deadline_epoch - record.created), 0)
        hours, rest = divmod(remaining, 3600)
        minutes, seconds = divmod(rest, 60)
        return f" [{hours:02d}:{minutes:02d}:{seconds:02d} left]"

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        color, attrs = _LEVEL_COLORS.get(record.levelno, (None, []))
        label = _LEVEL_LABELS.get(record.levelno, "???")
        prefix = colored(f"[{label}]", color, attrs=attrs) if color else f"[{label}]"
        return (
            f"{prefix} {self._timestamp(record)}"
            f"{self._countdown(record)} {msg}"
        )


# ── Public API ──────────────────────────────────────────────────────

SILENCED_LOGGERS = (
    "urllib3", "httpx", "httpx2", "pydantic_ai", "openai", "playwright",
    "httpcore", "httpcore2", "fastembed", "huggingface_hub", "filelock", "asyncio",
)


def configure_logging(level: int = logging.DEBUG):
    """Configure root logger with colored output and silence noisy libraries."""
    root = logging.getLogger()
    root.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(ColoredFormatter("%(message)s"))
    handler.setLevel(level)

    root.addHandler(handler)
    root.setLevel(level)

    for name in SILENCED_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)