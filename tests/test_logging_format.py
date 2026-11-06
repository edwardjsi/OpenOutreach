# tests/test_logging_format.py
"""Log lines carry an Indian-time timestamp after the level label."""
import logging
import re

from linkedin.logging import ColoredFormatter


def test_formatter_puts_ist_time_after_level():
    formatter = ColoredFormatter("%(message)s")
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname=__file__, lineno=1,
        msg="hello", args=(), exc_info=None,
    )

    line = formatter.format(record)

    assert re.match(
        r"^\[INF\] \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} IST hello$",
        line,
    ), line
