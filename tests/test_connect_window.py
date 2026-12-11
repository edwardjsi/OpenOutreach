# tests/test_connect_window.py
"""Connect-window pacing: 20 connects spread across 2 hours from daemon start."""
from datetime import timedelta

import pytest
from django.utils import timezone

from linkedin.models import Task
from linkedin.tasks import scheduler


@pytest.fixture(autouse=True)
def _reset_connect_anchor():
    scheduler._connect_window_anchor = None
    yield
    scheduler._connect_window_anchor = None


def _anchor():
    anchor = timezone.now()
    scheduler.set_connect_window_anchor(anchor)
    return anchor


def test_first_connect_is_immediate():
    anchor = _anchor()
    assert scheduler.seconds_until_connect_window(now=anchor) == 0


def test_full_quota_splits_window_evenly():
    anchor = _anchor()
    delay = scheduler.connect_delay_seconds(20, now=anchor)
    assert 306 <= delay <= 360  # 7200 / 20 = 360, downward jitter


def test_spacing_uses_remaining_window_and_quota():
    anchor = _anchor()
    now = anchor + timedelta(hours=1)
    delay = scheduler.connect_delay_seconds(10, now=now)
    assert 306 <= delay <= 360  # 3600 / 10 = 360


def test_window_closed_targets_next_day():
    anchor = _anchor()
    now = anchor + timedelta(hours=2, minutes=1)
    delay = scheduler.connect_delay_seconds(5, now=now)
    assert delay == pytest.approx(24 * 3600 - 7260, abs=1)


def test_next_window_skips_the_current_window():
    anchor = _anchor()
    assert scheduler.seconds_until_next_connect_window(now=anchor) == pytest.approx(
        24 * 3600, abs=1,
    )
    assert scheduler.seconds_until_next_connect_window(
        now=anchor + timedelta(hours=1),
    ) == pytest.approx(23 * 3600, abs=1)


def test_zero_quota_targets_next_day():
    anchor = _anchor()
    assert scheduler.connect_delay_seconds(0, now=anchor) == pytest.approx(
        24 * 3600, abs=1,
    )


def test_delay_never_drops_below_floor():
    anchor = _anchor()
    now = anchor + timedelta(hours=1, minutes=59)
    assert scheduler.connect_delay_seconds(20, now=now) >= 60


@pytest.mark.django_db
def test_align_pulls_pending_connects_to_window_start():
    anchor = _anchor()
    pending = Task.objects.create(
        task_type=Task.TaskType.CONNECT,
        scheduled_at=anchor + timedelta(days=1),
    )
    done = Task.objects.create(
        task_type=Task.TaskType.CONNECT,
        status=Task.Status.COMPLETED,
        scheduled_at=anchor + timedelta(days=1),
    )

    updated = scheduler.align_pending_connects(now=anchor)

    assert updated == 1
    pending.refresh_from_db()
    done.refresh_from_db()
    assert pending.scheduled_at == anchor
    assert done.scheduled_at == anchor + timedelta(days=1)


@pytest.mark.django_db
def test_same_day_restart_reuses_the_anchor(fake_session):
    profile = fake_session.linkedin_profile
    morning = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)

    assert scheduler.open_connect_window(profile, when=morning) is True
    assert profile.connect_window_anchor == morning

    later = morning + timedelta(minutes=30)
    assert scheduler.open_connect_window(profile, when=later) is False
    assert scheduler._connect_window_anchor == morning


@pytest.mark.django_db
def test_same_day_restart_after_window_reanchors(fake_session):
    profile = fake_session.linkedin_profile
    morning = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)
    scheduler.open_connect_window(profile, when=morning)

    later = morning + timedelta(hours=scheduler.CONNECT_WINDOW_HOURS, minutes=5)
    assert scheduler.open_connect_window(profile, when=later) is True
    assert profile.connect_window_anchor == later
    assert scheduler._connect_window_anchor == later


@pytest.mark.django_db
def test_next_day_restart_opens_a_new_window(fake_session):
    profile = fake_session.linkedin_profile
    morning = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)
    scheduler.open_connect_window(profile, when=morning)

    next_day = morning + timedelta(days=1)
    assert scheduler.open_connect_window(profile, when=next_day) is True
    assert profile.connect_window_anchor == next_day
