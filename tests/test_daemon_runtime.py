# tests/test_daemon_runtime.py
"""Daemon lifetime: the process stops DAEMON_MAX_RUNTIME_HOURS after start."""
from __future__ import annotations

import pytest

from linkedin import daemon


@pytest.fixture(autouse=True)
def _reset_runtime_countdown():
    yield
    from linkedin.logging import clear_runtime_countdown

    clear_runtime_countdown()


@pytest.fixture(autouse=True)
def _isolate_diagnostics(tmp_path, monkeypatch):
    from linkedin import diagnostics

    monkeypatch.setattr(diagnostics, "DIAGNOSTICS_DIR", tmp_path)
    monkeypatch.setattr(diagnostics, "DAEMON_STOP_FILE", tmp_path / "daemon-stop.txt")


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


def _run_two_task_loop(monkeypatch, fake_session, reauth_side_effect, handler_exc=None):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from django.utils import timezone

    from linkedin.exceptions import AuthenticationError
    from linkedin.models import Task

    calls: list[int] = []
    now = timezone.now()
    t1 = Task.objects.create(
        task_type=Task.TaskType.FOLLOW_UP,
        payload={"campaign_id": fake_session.campaign.pk, "public_id": "first"},
        scheduled_at=now - timedelta(seconds=2),
    )
    t2 = Task.objects.create(
        task_type=Task.TaskType.FOLLOW_UP,
        payload={"campaign_id": fake_session.campaign.pk, "public_id": "second"},
        scheduled_at=now - timedelta(seconds=1),
    )

    def fake_handler(task, session, qualifiers):
        calls.append(task.pk)
        if task.pk == t1.pk:
            raise handler_exc or AuthenticationError("401 Unauthorized")

    session = SimpleNamespace(
        django_user=fake_session.django_user,
        linkedin_profile=fake_session.linkedin_profile,
        campaign=fake_session.campaign,
        campaigns=[fake_session.campaign],
        page=None,
        context=None,
        browser=None,
        reauthenticate=MagicMock(side_effect=reauth_side_effect),
        mark_page_crashed=lambda: None,
    )
    monkeypatch.setitem(daemon._HANDLERS, Task.TaskType.FOLLOW_UP, fake_handler)
    monkeypatch.setattr(daemon, "_build_qualifiers", lambda *a, **kw: {})
    monkeypatch.setattr(daemon, "_run_catchup_preflight", lambda s: None)
    monkeypatch.setattr(daemon, "seconds_until_active", lambda: 0)
    from linkedin.tasks import scheduler

    monkeypatch.setattr(scheduler, "seed_catchup_scan", lambda: None)
    monkeypatch.setattr(scheduler, "align_pending_catchup_scans", lambda: None)
    monkeypatch.setattr(scheduler, "catchup_scan_ran_today", lambda: True)
    monkeypatch.setattr(scheduler, "open_connect_window", lambda p: False)
    monkeypatch.setattr(scheduler, "drop_sequence_connect_tasks", lambda c: None)
    monkeypatch.setattr(scheduler, "reconcile", lambda s: None)
    monkeypatch.setattr(daemon, "sleep_with_heartbeat", lambda *a, **kw: (_ for _ in ()).throw(StopIteration))

    try:
        daemon.run_daemon(session)
    except StopIteration:
        pass

    t1.refresh_from_db()
    t2.refresh_from_db()
    return t1, t2, calls, session


@pytest.mark.django_db
def test_failed_reauth_stops_daemon_immediately(monkeypatch, fake_session):
    t1, t2, calls, session = _run_two_task_loop(
        monkeypatch, fake_session, RuntimeError("Login failed – no redirect to feed"),
    )

    assert calls == [t1.pk]
    assert session.reauthenticate.call_count == 1
    assert t1.status == t1.Status.FAILED
    assert t2.status == t2.Status.PENDING


@pytest.mark.django_db
def test_successful_reauth_continues_to_next_task(monkeypatch, fake_session):
    t1, t2, calls, session = _run_two_task_loop(monkeypatch, fake_session, None)

    assert calls == [t1.pk, t2.pk]
    assert session.reauthenticate.call_count == 1
    assert t1.status == t1.Status.FAILED
    assert t2.status == t2.Status.COMPLETED


@pytest.mark.django_db
def test_login_failure_stops_daemon_immediately(monkeypatch, fake_session):
    from linkedin.exceptions import LoginFailedError

    t1, t2, calls, session = _run_two_task_loop(
        monkeypatch, fake_session, None,
        handler_exc=LoginFailedError("Login failed – no redirect to feed"),
    )

    assert calls == [t1.pk]
    assert session.reauthenticate.call_count == 0
    assert t1.status == t1.Status.FAILED
    assert t2.status == t2.Status.PENDING


def test_repeated_error_tracker_resets_on_different_error_and_reset():
    tracker = daemon._RepeatedErrorTracker(3)

    assert tracker.record(RuntimeError("boom")) == 1
    assert tracker.record(RuntimeError("boom")) == 2
    assert tracker.record(ValueError("boom")) == 1
    assert tracker.record(RuntimeError("boom")) == 1
    tracker.reset()
    assert tracker.record(RuntimeError("boom")) == 1


def test_repeated_error_tracker_exceeds_only_after_limit():
    tracker = daemon._RepeatedErrorTracker(3)

    for expected in (1, 2, 3):
        assert tracker.record(RuntimeError("same")) == expected
        assert not tracker.exceeded()

    assert tracker.record(RuntimeError("same")) == 4
    assert tracker.exceeded()


def _run_failing_task_loop(monkeypatch, fake_session, task_count, make_exc):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from django.utils import timezone

    from linkedin.models import Task

    now = timezone.now()
    tasks = [
        Task.objects.create(
            task_type=Task.TaskType.FOLLOW_UP,
            payload={"campaign_id": fake_session.campaign.pk, "public_id": f"row-{index}"},
            scheduled_at=now - timedelta(seconds=task_count - index),
        )
        for index in range(task_count)
    ]
    calls: list[int] = []

    def fake_handler(task, session, qualifiers):
        calls.append(task.pk)
        exc = make_exc(len(calls))
        if exc is not None:
            raise exc

    session = SimpleNamespace(
        django_user=fake_session.django_user,
        linkedin_profile=fake_session.linkedin_profile,
        campaign=fake_session.campaign,
        campaigns=[fake_session.campaign],
        page=None,
        context=None,
        browser=None,
        reauthenticate=MagicMock(),
        mark_page_crashed=lambda: None,
    )
    monkeypatch.setitem(daemon._HANDLERS, Task.TaskType.FOLLOW_UP, fake_handler)
    monkeypatch.setattr(daemon, "_build_qualifiers", lambda *a, **kw: {})
    monkeypatch.setattr(daemon, "_run_catchup_preflight", lambda s: None)
    monkeypatch.setattr(daemon, "seconds_until_active", lambda: 0)
    from linkedin.tasks import scheduler

    monkeypatch.setattr(scheduler, "seed_catchup_scan", lambda: None)
    monkeypatch.setattr(scheduler, "align_pending_catchup_scans", lambda: None)
    monkeypatch.setattr(scheduler, "catchup_scan_ran_today", lambda: True)
    monkeypatch.setattr(scheduler, "open_connect_window", lambda p: False)
    monkeypatch.setattr(scheduler, "drop_sequence_connect_tasks", lambda c: None)
    monkeypatch.setattr(scheduler, "reconcile", lambda s: None)
    monkeypatch.setattr(daemon, "sleep_with_heartbeat", lambda *a, **kw: (_ for _ in ()).throw(StopIteration))

    try:
        daemon.run_daemon(session)
    except StopIteration:
        pass

    for task in tasks:
        task.refresh_from_db()
    return tasks, calls, session


@pytest.mark.django_db
def test_same_task_error_stops_daemon_after_more_than_three(monkeypatch, fake_session):
    tasks, calls, _ = _run_failing_task_loop(
        monkeypatch, fake_session, task_count=5,
        make_exc=lambda n: RuntimeError("same boom"),
    )

    assert calls == [t.pk for t in tasks[:4]]
    assert all(t.status == t.Status.FAILED for t in tasks[:4])
    assert tasks[4].status == tasks[4].Status.PENDING


@pytest.mark.django_db
def test_repeated_error_stop_writes_clear_report(monkeypatch, fake_session, tmp_path, caplog):
    import logging

    with caplog.at_level(logging.ERROR):
        tasks, calls, _ = _run_failing_task_loop(
            monkeypatch, fake_session, task_count=5,
            make_exc=lambda n: RuntimeError("same boom"),
        )

    report = (tmp_path / "daemon-stop.txt").read_text()
    assert "Reason: same error persisted 4 times (limit 3)" in report
    assert "Error: RuntimeError: same boom" in report
    assert f"Task: {tasks[3]}" in report
    assert f"task_type: {tasks[3].task_type}" in report
    assert "Traceback:" in report
    assert "RuntimeError: same boom" in report

    stop_messages = [r.message for r in caplog.records if "Daemon stopped" in r.message]
    assert stop_messages
    assert "same error persisted 4 times (limit 3)" in stop_messages[0]
    assert "RuntimeError: same boom" in stop_messages[0]
    assert f"task {tasks[3]}" in stop_messages[0]
    assert any("Daemon stop report saved" in r.message for r in caplog.records)


@pytest.mark.django_db
def test_different_task_errors_do_not_stop_daemon(monkeypatch, fake_session):
    tasks, calls, _ = _run_failing_task_loop(
        monkeypatch, fake_session, task_count=5,
        make_exc=lambda n: RuntimeError(f"boom {n}"),
    )

    assert calls == [t.pk for t in tasks]
    assert all(t.status == t.Status.FAILED for t in tasks)


@pytest.mark.django_db
def test_successful_task_resets_repeated_error_count(monkeypatch, fake_session):
    tasks, calls, _ = _run_failing_task_loop(
        monkeypatch, fake_session, task_count=6,
        make_exc=lambda n: None if n == 3 else RuntimeError("same boom"),
    )

    assert calls == [t.pk for t in tasks]
    assert tasks[2].status == tasks[2].Status.COMPLETED
    assert all(t.status == t.Status.FAILED for i, t in enumerate(tasks) if i != 2)


@pytest.mark.django_db
def test_same_auth_error_stops_daemon_after_more_than_three(monkeypatch, fake_session):
    from linkedin.exceptions import AuthenticationError

    tasks, calls, session = _run_failing_task_loop(
        monkeypatch, fake_session, task_count=5,
        make_exc=lambda n: AuthenticationError("401 Unauthorized"),
    )

    assert calls == [t.pk for t in tasks[:4]]
    assert session.reauthenticate.call_count == 4
    assert tasks[4].status == tasks[4].Status.PENDING
