# tests/test_logging_format.py
"""Log lines carry an Indian-time timestamp after the level label."""
import logging
import re

from linkedin import logging as logmod
from linkedin.logging import ColoredFormatter


def _record():
    return logging.LogRecord(
        name="test", level=logging.INFO, pathname=__file__, lineno=1,
        msg="hello", args=(), exc_info=None,
    )


def test_formatter_puts_ist_time_after_level():
    formatter = ColoredFormatter("%(message)s")
    line = formatter.format(_record())

    assert re.match(
        r"^\[INF\] \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} IST hello$",
        line,
    ), line


def test_formatter_shows_daemon_countdown(monkeypatch):
    formatter = ColoredFormatter("%(message)s")
    record = _record()
    monkeypatch.setattr(
        logmod, "_runtime_deadline_epoch", record.created + 3725,
    )

    line = formatter.format(record)

    assert re.match(
        r"^\[INF\] \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} IST "
        r"\[01:02:05 left\] hello$",
        line,
    ), line


def test_formatter_countdown_stops_at_zero(monkeypatch):
    formatter = ColoredFormatter("%(message)s")
    record = _record()
    monkeypatch.setattr(logmod, "_runtime_deadline_epoch", record.created - 5)

    line = formatter.format(record)

    assert "[00:00:00 left] hello" in line, line
