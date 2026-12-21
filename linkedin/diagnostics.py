# linkedin/diagnostics.py
"""Capture page state on automation failures for post-mortem debugging."""
from __future__ import annotations

import logging
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from linkedin.conf import DIAGNOSTICS_DIR, ROOT_DIR

logger = logging.getLogger(__name__)

# Durable record of the last fatal stop reason. `data/` is the mounted volume
# in Docker, so the report survives a stopped/recreated container.
DAEMON_STOP_FILE = ROOT_DIR / "data" / "daemon-stop.txt"


def write_daemon_stop_report(reason: str, error: BaseException | None = None, task=None) -> Path:
    """Persist a clear daemon stop summary (error type, message, task, traceback)."""
    lines = [
        f"Daemon stopped at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Reason: {reason}",
    ]
    if error is not None:
        lines.append(f"Error: {type(error).__name__}: {error}")
    if task is not None:
        lines.append(f"Task: {task}")
        for field in ("pk", "task_type", "status", "payload"):
            try:
                value = getattr(task, field)
            except Exception:
                continue
            lines.append(f"{field}: {value}")
    if error is not None:
        lines.append("")
        lines.append("Traceback:")
        tb = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        lines.extend(tb.rstrip().splitlines())
    DAEMON_STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
    DAEMON_STOP_FILE.write_text("\n".join(lines) + "\n")
    return DAEMON_STOP_FILE


def capture_failure(session, error: BaseException) -> None:
    """Save page HTML, screenshot, and error details into a per-failure folder."""
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    error_name = type(error).__name__
    folder = DIAGNOSTICS_DIR / f"{timestamp}_{error_name}"
    folder.mkdir(parents=True, exist_ok=True)

    # Error traceback
    tb = traceback.format_exception(type(error), error, error.__traceback__)
    (folder / "error.txt").write_text("".join(tb))

    page = getattr(session, "page", None)
    if page is None or page.is_closed():
        logger.debug("No live page — skipping HTML/screenshot capture")
        (folder / "page.html").write_text("<!-- page was None or closed -->")
        return

    try:
        (folder / "page.html").write_text(page.content())
    except Exception as exc:
        logger.debug("Failed to capture HTML: %s", exc)

    try:
        page.screenshot(path=str(folder / "screenshot.png"))
    except Exception as exc:
        logger.debug("Failed to capture screenshot: %s", exc)

    logger.info("Failure diagnostics saved → %s", folder)


@contextmanager
def failure_diagnostics(session):
    """Context manager that captures diagnostics on unhandled exceptions."""
    try:
        yield
    except Exception as exc:
        try:
            capture_failure(session, exc)
        except Exception as cap_exc:
            logger.debug("Diagnostic capture itself failed: %s", cap_exc)
        raise
