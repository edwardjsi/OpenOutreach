# tests/test_catchup.py
"""Catch Up automation: event classification, scanning, sending, sequences."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from chat.models import ChatMessage
from crm.models import Deal, Lead
from linkedin.actions.catchup import classify_event
from linkedin.models import ActionLog, Campaign, DraftedCatchUp, Task
from linkedin.tasks import scheduler
from linkedin.tasks.catchup import (
    CATCHUP_CAMPAIGN_NAME,
    handle_catchup_scan,
    handle_send_catchup,
)
from linkedin.tasks.connect import handle_connect
from linkedin.tasks.follow_up import (
    CATCHUP_INTERVALS,
    get_catchup_messages,
    handle_follow_up,
)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Happy birthday! Hope you have a great day.", "Happy Birthday"),
        ("Happy belated birthday!", "Happy Belated Birthday"),
        ("Congrats on your work anniversary!", "Work Anniversary"),
        ("Congrats on starting a new position!", "Starting a New Position"),
        ("Just checking in", "Catch Up"),
    ],
)
def test_classify_event(text, expected):
    assert classify_event(text) == expected


def test_birthday_sequence_has_seven_messages():
    messages = get_catchup_messages("Happy Birthday")
    assert len(messages) == len(CATCHUP_INTERVALS) == 7
    assert "birthday" in messages[0].lower()


def test_catchup_scan_runs_after_connect_window():
    anchor = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)
    scheduler.set_connect_window_anchor(anchor)
    assert scheduler.catchup_scan_delay_seconds(now=anchor) == 2 * 3600 + 600


def test_catchup_scan_wraps_to_next_day():
    anchor = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)
    scheduler.set_connect_window_anchor(anchor)
    later = anchor + timedelta(hours=3)
    assert scheduler.catchup_scan_delay_seconds(now=later) == pytest.approx(
        83400,  # next day 11:10 minus today 12:00
    )


@pytest.mark.django_db
def test_scan_creates_drafts_and_send_tasks(fake_session):
    cards = [{
        "name": "Alice Smith",
        "profile_url": "https://www.linkedin.com/in/alice/",
        "draft_text": "Happy birthday!",
        "event_type": "Happy Birthday",
    }]
    task = Task.objects.create(
        task_type=Task.TaskType.CATCHUP_SCAN,
        payload={},
        scheduled_at=timezone.now(),
    )
    task.mark_running()

    with patch("linkedin.actions.catchup.scan_catchup_cards", return_value=cards):
        handle_catchup_scan(task, fake_session, {})

    draft = DraftedCatchUp.objects.get()
    assert draft.name == "Alice Smith"
    assert draft.event_type == "Happy Birthday"
    assert Task.objects.filter(
        task_type=Task.TaskType.SEND_CATCHUP,
        payload__draft_id=draft.pk,
    ).exists()
    assert Task.objects.filter(
        task_type=Task.TaskType.CATCHUP_SCAN,
        status=Task.Status.PENDING,
    ).exists()


@pytest.mark.django_db
def test_send_creates_connected_deal_and_follow_up(fake_session):
    draft = DraftedCatchUp.objects.create(
        profile_url="https://www.linkedin.com/in/alice/",
        name="Alice Smith",
        event_type="Happy Birthday",
        draft_text="Happy birthday!",
    )
    task = Task.objects.create(
        task_type=Task.TaskType.SEND_CATCHUP,
        payload={"draft_id": draft.pk},
        scheduled_at=timezone.now(),
    )

    with patch(
        "linkedin.actions.catchup.send_catchup_message", return_value=True,
    ) as send:
        handle_send_catchup(task, fake_session, {})

    draft.refresh_from_db()
    assert draft.status == DraftedCatchUp.Status.SENT
    assert draft.sent_at is not None

    deal = Deal.objects.get(
        lead__public_identifier="alice",
        campaign__name=CATCHUP_CAMPAIGN_NAME,
    )
    assert deal.state == "Connected"
    assert deal.profile_summary["event_type"] == "Happy Birthday"
    assert deal.profile_summary["name"] == "Alice Smith"
    assert deal.profile_summary["catchup_msg_index"] == 0

    send.assert_called_once_with(fake_session, "Alice Smith", "Happy birthday!")
    assert ActionLog.objects.filter(
        action_type=ActionLog.ActionType.FOLLOW_UP,
    ).count() == 1
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="alice",
    ).exists()


@pytest.mark.django_db
def test_send_skips_lead_with_existing_deal(fake_session):
    lead = Lead.objects.create(
        public_identifier="alice",
        linkedin_url="https://www.linkedin.com/in/alice/",
    )
    Deal.objects.create(
        lead=lead,
        campaign=fake_session.campaign,
        state="Connected",
        profile_summary={},
    )
    draft = DraftedCatchUp.objects.create(
        profile_url="https://www.linkedin.com/in/alice/",
        name="Alice Smith",
        event_type="Happy Birthday",
        draft_text="Happy birthday!",
    )
    task = Task.objects.create(
        task_type=Task.TaskType.SEND_CATCHUP,
        payload={"draft_id": draft.pk},
        scheduled_at=timezone.now(),
    )

    with patch(
        "linkedin.actions.catchup.send_catchup_message", return_value=True,
    ) as send:
        handle_send_catchup(task, fake_session, {})

    draft.refresh_from_db()
    assert draft.status == DraftedCatchUp.Status.SKIPPED
    send.assert_not_called()


def _catchup_deal(session, days_since_send=3):
    campaign, _ = Campaign.objects.get_or_create(name=CATCHUP_CAMPAIGN_NAME)
    campaign.users.add(session.django_user)
    lead = Lead.objects.create(
        public_identifier="bob",
        linkedin_url="https://www.linkedin.com/in/bob/",
        urn="urn:li:member:456",
    )
    sent_at = timezone.now() - timedelta(days=days_since_send)
    deal = Deal.objects.create(
        lead=lead,
        campaign=campaign,
        state="Connected",
        profile_summary={
            "event_type": "Happy Birthday",
            "name": "Bob Jones",
            "catchup_sent_at": sent_at.isoformat(),
            "catchup_msg_index": 0,
        },
    )
    session.campaign = campaign
    task = Task.objects.create(
        task_type=Task.TaskType.FOLLOW_UP,
        payload={"public_id": "bob", "campaign_id": campaign.pk},
        scheduled_at=timezone.now(),
    )
    task.mark_running()
    return deal, task


@pytest.mark.django_db
def test_follow_up_sends_first_nudge_when_due(fake_session):
    deal, task = _catchup_deal(fake_session, days_since_send=3)

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_follow_up(task, fake_session, {})

    assert send.called
    assert "birthday" in send.call_args.args[2].lower()
    deal.refresh_from_db()
    assert deal.profile_summary["catchup_msg_index"] == 1
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="bob",
        status=Task.Status.PENDING,
    ).exists()


@pytest.mark.django_db
def test_follow_up_stops_when_lead_replies(fake_session):
    deal, task = _catchup_deal(fake_session, days_since_send=3)
    ChatMessage.objects.create(
        content_type=ContentType.objects.get_for_model(Lead),
        object_id=deal.lead_id,
        content="Thanks!",
        linkedin_urn="urn:li:msg:catchup-reply",
        is_outgoing=False,
    )

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_follow_up(task, fake_session, {})

    send.assert_not_called()
    deal.refresh_from_db()
    assert deal.state == "Completed"

@pytest.mark.django_db
def test_legacy_deal_without_sent_marker_continues_sequence(fake_session):
    campaign, _ = Campaign.objects.get_or_create(name=CATCHUP_CAMPAIGN_NAME)
    campaign.users.add(fake_session.django_user)
    lead = Lead.objects.create(
        public_identifier="carol",
        linkedin_url="https://www.linkedin.com/in/carol/",
        urn="urn:li:member:789",
    )
    deal = Deal.objects.create(
        lead=lead,
        campaign=campaign,
        state="Connected",
        profile_summary={"event_type": "Happy Birthday", "name": "Carol Jones"},
        creation_date=timezone.now() - timedelta(days=3),
    )
    fake_session.campaign = campaign
    task = Task.objects.create(
        task_type=Task.TaskType.FOLLOW_UP,
        payload={"public_id": "carol", "campaign_id": campaign.pk},
        scheduled_at=timezone.now(),
    )
    task.mark_running()

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_follow_up(task, fake_session, {})

    assert send.called
    deal.refresh_from_db()
    assert deal.profile_summary["catchup_msg_index"] == 1
    assert "catchup_sent_at" in deal.profile_summary

@pytest.mark.django_db
def test_drop_catchup_connect_tasks_only_removes_catchup():
    catchup, _ = Campaign.objects.get_or_create(name=CATCHUP_CAMPAIGN_NAME)
    regular, _ = Campaign.objects.get_or_create(name="Regular Campaign")
    catchup_task = Task.objects.create(
        task_type=Task.TaskType.CONNECT,
        payload={"campaign_id": catchup.pk},
        scheduled_at=timezone.now(),
    )
    regular_task = Task.objects.create(
        task_type=Task.TaskType.CONNECT,
        payload={"campaign_id": regular.pk},
        scheduled_at=timezone.now(),
    )

    deleted = scheduler.drop_catchup_connect_tasks([catchup, regular])

    assert deleted == 1
    assert not Task.objects.filter(pk=catchup_task.pk).exists()
    assert Task.objects.filter(pk=regular_task.pk).exists()


@pytest.mark.django_db
def test_connect_skips_campaign_without_qualifier(fake_session):
    campaign, _ = Campaign.objects.get_or_create(name=CATCHUP_CAMPAIGN_NAME)
    campaign.users.add(fake_session.django_user)
    fake_session.campaign = campaign
    task = Task.objects.create(
        task_type=Task.TaskType.CONNECT,
        payload={"campaign_id": campaign.pk},
        scheduled_at=timezone.now(),
    )

    handle_connect(task, fake_session, {})  # must not raise AttributeError
