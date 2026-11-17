# tests/test_daemon_runtime.py
"""Daemon lifetime: the process stops DAEMON_MAX_RUNTIME_HOURS after start."""
from __future__ import annotations

import pytest

from linkedin import daemon


class _Clock:
    def __init__(self, now: float = 0.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_counts_down_from_construction():
    clock = _Clock()
    limit = daemon.RuntimeLimit(2, clock=clock)
    assert limit.remaining() == pytest.approx(7200)
    clock.now = 1800
    assert limit.remaining() == pytest.approx(5400)
    assert not limit.expired()


def test_expires_at_deadline():
    clock = _Clock()
    limit = daemon.RuntimeLimit(2, clock=clock)
    clock.now = 7199.9
    assert not limit.expired()
    clock.now = 7200
    assert limit.expired()
    assert limit.remaining() == 0


def test_clamps_sleeps_to_remaining_budget():
    clock = _Clock()
    limit = daemon.RuntimeLimit(2, clock=clock)
    assert limit.clamp(3600) == pytest.approx(3600)
    clock.now = 7100
    assert limit.clamp(3600) == pytest.approx(100)
    clock.now = 7300
    assert limit.clamp(3600) == 0


def test_none_hours_runs_until_stopped():
    clock = _Clock()
    limit = daemon.RuntimeLimit(None, clock=clock)
    clock.now = 10**9
    assert not limit.expired()
    assert limit.clamp(3600) == pytest.approx(3600)


def test_break_is_clamped_to_remaining_budget(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(daemon, "sleep_with_heartbeat", lambda s, h, c: slept.append(s))
    monkeypatch.setattr(daemon.time, "monotonic", lambda: 7200.0)
    monkeypatch.setattr(daemon.random, "uniform", lambda a, b: b)

    rhythm = daemon._HumanRhythmBreak(daemon.Heartbeat())
    rhythm._burst_start = 0.0
    rhythm._burst_duration = 1.0

    rhythm.maybe_break(max_seconds=300)

    assert slept == [pytest.approx(300)]


def test_runtime_covers_the_four_hour_schedule():
    """The daemon must outlive connects + Catch Up + the batched message hour."""
    from linkedin.conf import (
        DAEMON_MAX_RUNTIME_HOURS,
        MESSAGE_WINDOW_HOURS,
        MESSAGE_WINDOW_START_HOURS,
    )

    assert DAEMON_MAX_RUNTIME_HOURS is not None
    schedule_end = (MESSAGE_WINDOW_START_HOURS + MESSAGE_WINDOW_HOURS) * 3600
    assert DAEMON_MAX_RUNTIME_HOURS * 3600 >= schedule_end