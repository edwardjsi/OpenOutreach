# tests/test_catchup.py
"""Catch Up automation: event classification, scanning, sending, sequences."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from chat.models import ChatMessage
from crm.models import Deal, Lead
from linkedin.actions.catchup import classify_event, parse_message_label
from linkedin.models import ActionLog, Campaign, DraftedCatchUp, Task
from linkedin.tasks import scheduler
from linkedin.tasks.catchup import (
    CATCHUP_CAMPAIGN_NAME,
    _opted_out_greeting,
    handle_catchup_scan,
    handle_send_catchup,
)
from linkedin.tasks.connect import handle_connect
from linkedin.tasks.follow_up import (
    handle_follow_up,
)
from linkedin.tasks.sequence import (
    SEQUENCE_INTERVALS,
    get_sequence_messages,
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


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Congrats on starting your new role at Wipro \u2013 Kao USA Inc.!", "Starting a New Position"),
        ("Congrats on the promotion!", "Starting a New Position"),
        ("Congrats on your 5 year anniversary at Tata Consultancy Services!", "Work Anniversary"),
        ("Wishing you a very happy birthday!", "Happy Birthday"),
        ("Happy belated birthday!", "Happy Belated Birthday"),
    ],
)
def test_classify_card_text(text, expected):
    """Card text as LinkedIn exposes it in the Message button's aria-label."""
    assert classify_event(text) == expected


@pytest.mark.parametrize(
    "label,expected",
    [
        (
            "Message Harish S: Wishing you a very happy birthday!",
            ("Harish S", "Wishing you a very happy birthday!"),
        ),
        (
            "Message Sathya Prasad Ramesh: Congrats on your 5 year anniversary at Tata Consultancy Services!",
            ("Sathya Prasad Ramesh", "Congrats on your 5 year anniversary at Tata Consultancy Services!"),
        ),
        (
            "Message Logeshwaran D: Congrats on starting your new role at Wipro \u2013 Kao USA Inc.!",
            ("Logeshwaran D", "Congrats on starting your new role at Wipro \u2013 Kao USA Inc.!"),
        ),
        ("Message John Doe", ("", "")),
        ("Open reactions menu", ("", "")),
        ("", ("", "")),
    ],
)
def test_parse_message_label(label, expected):
    assert parse_message_label(label) == expected


def test_birthday_sequence_has_seven_messages():
    campaign = SimpleNamespace(sequence_file="catchup_messages.md")
    messages = get_sequence_messages(campaign, "Happy Birthday")
    assert len(messages) == len(SEQUENCE_INTERVALS) == 7
    assert "birthday" in messages[0].lower()


def test_unknown_event_uses_the_generic_section():
    """An unnamed card type must not fall back to the birthday copy."""
    campaign = SimpleNamespace(sequence_file="catchup_messages.md")
    messages = get_sequence_messages(campaign, "Catch Up Event")
    assert messages
    assert "birthday" not in messages[0].lower()
    assert "self-assessment" in messages[0].lower()


def test_catchup_scan_runs_after_connect_window():
    anchor = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)
    scheduler.set_connect_window_anchor(anchor)
    assert scheduler.catchup_scan_delay_seconds(now=anchor) == (
        scheduler.CONNECT_WINDOW_HOURS * 3600 + 600
    )


def test_catchup_scan_wraps_to_next_day():
    anchor = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)
    scheduler.set_connect_window_anchor(anchor)
    later = anchor + timedelta(hours=3)
    assert scheduler.catchup_scan_delay_seconds(now=later) == pytest.approx(
        85200,  # next day 11:40 minus today 12:00
    )


@pytest.mark.django_db
def test_align_moves_scan_when_none_completed_today():
    anchor = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)
    scheduler.set_connect_window_anchor(anchor)
    pending = Task.objects.create(
        task_type=Task.TaskType.CATCHUP_SCAN,
        scheduled_at=anchor + timedelta(days=1),
    )

    updated = scheduler.align_pending_catchup_scans(now=anchor)

    assert updated == 1
    pending.refresh_from_db()
    assert pending.scheduled_at == anchor


@pytest.mark.django_db
def test_align_keeps_scan_when_one_completed_today():
    anchor = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)
    scheduler.set_connect_window_anchor(anchor)
    Task.objects.create(
        task_type=Task.TaskType.CATCHUP_SCAN,
        status=Task.Status.COMPLETED,
        scheduled_at=anchor,
        completed_at=timezone.now(),
    )
    pending = Task.objects.create(
        task_type=Task.TaskType.CATCHUP_SCAN,
        scheduled_at=anchor + timedelta(days=1),
    )

    updated = scheduler.align_pending_catchup_scans(now=anchor + timedelta(hours=1))

    assert updated == 0
    pending.refresh_from_db()
    assert pending.scheduled_at == anchor + timedelta(days=1)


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
def test_scan_queues_second_event_for_active_catchup_lead(fake_session):
    catchup, _ = Campaign.objects.get_or_create(
        name=CATCHUP_CAMPAIGN_NAME,
        defaults={"kind": Campaign.Kind.SEQUENCE},
    )
    lead = Lead.objects.create(
        public_identifier="alice",
        linkedin_url="https://www.linkedin.com/in/alice/",
    )
    Deal.objects.create(
        lead=lead,
        campaign=catchup,
        state="Connected",
        profile_summary={"seq_event_type": "Happy Birthday"},
    )
    cards = [{
        "name": "Alice Smith",
        "profile_url": "https://www.linkedin.com/in/alice/",
        "draft_text": "Congrats on your work anniversary!",
        "event_type": "Work Anniversary",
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
    assert draft.event_type == "Work Anniversary"
    assert Task.objects.filter(
        task_type=Task.TaskType.SEND_CATCHUP,
        payload__draft_id=draft.pk,
    ).exists()


@pytest.mark.django_db
def test_scan_does_not_recreate_recent_same_event(fake_session):
    DraftedCatchUp.objects.create(
        profile_url="https://www.linkedin.com/in/alice/",
        name="Alice Smith",
        event_type="Happy Birthday",
        draft_text="Happy birthday!",
        status=DraftedCatchUp.Status.SENT,
    )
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

    assert DraftedCatchUp.objects.count() == 1
    assert not Task.objects.filter(task_type=Task.TaskType.SEND_CATCHUP).exists()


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
    assert deal.profile_summary["seq_event_type"] == "Happy Birthday"
    assert deal.profile_summary["seq_name"] == "Alice Smith"
    assert deal.profile_summary["seq_msg_index"] == 0

    send.assert_called_once_with(fake_session, "Alice Smith", "Happy birthday!")
    assert ActionLog.objects.filter(
        action_type=ActionLog.ActionType.FOLLOW_UP,
    ).count() == 1
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="alice",
    ).exists()


@pytest.mark.django_db
def test_send_acknowledges_new_event_during_active_sequence(fake_session):
    """A second event sends its card text but leaves the running sequence alone."""
    catchup, _ = Campaign.objects.get_or_create(
        name=CATCHUP_CAMPAIGN_NAME,
        defaults={
            "kind": Campaign.Kind.SEQUENCE,
            "sequence_file": "catchup_messages.md",
        },
    )
    lead = Lead.objects.create(
        public_identifier="alice",
        linkedin_url="https://www.linkedin.com/in/alice/",
    )
    existing_summary = {
        "seq_event_type": "Happy Birthday",
        "seq_name": "Alice Smith",
        "seq_started_at": (timezone.now() - timedelta(days=7)).isoformat(),
        "seq_msg_index": 2,
    }
    deal = Deal.objects.create(
        lead=lead,
        campaign=catchup,
        state="Connected",
        profile_summary=dict(existing_summary),
    )
    draft = DraftedCatchUp.objects.create(
        profile_url="https://www.linkedin.com/in/alice/",
        name="Alice Smith",
        event_type="Work Anniversary",
        draft_text="Congrats on your work anniversary!",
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
    send.assert_called_once()
    args = send.call_args.args
    assert args[0] is fake_session
    assert args[1] == "Alice Smith"
    assert args[2].startswith("Congrats on your work anniversary!")
    assert "15-question self-assessment" in args[2]
    assert "serious look" in args[2]
    deal.refresh_from_db()
    assert deal.state == "Connected"
    assert deal.profile_summary == existing_summary
    assert Deal.objects.filter(campaign=catchup, lead=lead).count() == 1
    assert not Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="alice",
    ).exists()


@pytest.mark.django_db
def test_send_new_event_after_completed_sequence_starts_fresh(fake_session):
    catchup, _ = Campaign.objects.get_or_create(
        name=CATCHUP_CAMPAIGN_NAME,
        defaults={
            "kind": Campaign.Kind.SEQUENCE,
            "sequence_file": "catchup_messages.md",
        },
    )
    lead = Lead.objects.create(
        public_identifier="alice",
        linkedin_url="https://www.linkedin.com/in/alice/",
    )
    deal = Deal.objects.create(
        lead=lead,
        campaign=catchup,
        state="Completed",
        outcome="unresponsive",
        reason="Sequence exhausted",
        profile_summary={
            "seq_event_type": "Happy Birthday",
            "seq_name": "Alice Smith",
            "seq_started_at": (timezone.now() - timedelta(days=50)).isoformat(),
            "seq_msg_index": 6,
        },
    )
    draft = DraftedCatchUp.objects.create(
        profile_url="https://www.linkedin.com/in/alice/",
        name="Alice Smith",
        event_type="Work Anniversary",
        draft_text="Congrats on your work anniversary!",
    )
    task = Task.objects.create(
        task_type=Task.TaskType.SEND_CATCHUP,
        payload={"draft_id": draft.pk},
        scheduled_at=timezone.now(),
    )

    with patch(
        "linkedin.actions.catchup.send_catchup_message", return_value=True,
    ):
        handle_send_catchup(task, fake_session, {})

    draft.refresh_from_db()
    assert draft.status == DraftedCatchUp.Status.SENT
    deal.refresh_from_db()
    assert deal.state == "Connected"
    assert deal.outcome == ""
    assert deal.reason == ""
    assert deal.profile_summary["seq_event_type"] == "Work Anniversary"
    assert deal.profile_summary["seq_msg_index"] == 0


@pytest.mark.django_db
def test_send_proceeds_for_lead_engaged_in_another_campaign(fake_session):
    """A Deal in another campaign must not block the Catch Up message."""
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
    assert draft.status == DraftedCatchUp.Status.SENT
    send.assert_called_once()
    assert Deal.objects.filter(
        lead__public_identifier="alice",
        campaign__name=CATCHUP_CAMPAIGN_NAME,
    ).exists()


@pytest.mark.parametrize(
    "wish",
    [
        "Wishing you a very happy birthday!",
        "Congrats on your 5 year anniversary at Tata Consultancy Services!",
        "Congrats on starting your new role at Wipro!",
    ],
)
def test_opted_out_greeting_keeps_any_event_wish(wish):
    message = _opted_out_greeting(SimpleNamespace(draft_text=wish))
    assert message.startswith(wish)
    assert "pass my name along" in message
    assert "15-question" not in message


@pytest.mark.django_db
def test_scan_queues_event_for_opted_out_lead(fake_session):
    """Opted-out leads still get a card draft so they can be wished."""
    Lead.objects.create(
        public_identifier="frank",
        linkedin_url="https://www.linkedin.com/in/frank/",
        finance_opt_out=True,
    )
    cards = [{
        "name": "Frank",
        "profile_url": "https://www.linkedin.com/in/frank/",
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
    assert draft.status == DraftedCatchUp.Status.PENDING
    assert Task.objects.filter(
        task_type=Task.TaskType.SEND_CATCHUP,
        payload__draft_id=draft.pk,
    ).exists()


def _catchup_deal(session, days_since_send=3):
    campaign, _ = Campaign.objects.get_or_create(
        name=CATCHUP_CAMPAIGN_NAME,
        defaults={
            "kind": Campaign.Kind.SEQUENCE,
            "sequence_file": "catchup_messages.md",
        },
    )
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
            "seq_event_type": "Happy Birthday",
            "seq_name": "Bob Jones",
            "seq_started_at": sent_at.isoformat(),
            "seq_msg_index": 0,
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
    assert "self-assessment" in send.call_args.args[2].lower()
    deal.refresh_from_db()
    assert deal.profile_summary["seq_msg_index"] == 1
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
    assert deal.state == "Connected"
    assert deal.profile_summary["seq_handoff_at"]
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="bob",
        status=Task.Status.PENDING,
    ).exists()

@pytest.mark.django_db
def test_legacy_deal_without_sent_marker_continues_sequence(fake_session):
    campaign, _ = Campaign.objects.get_or_create(
        name=CATCHUP_CAMPAIGN_NAME,
        defaults={
            "kind": Campaign.Kind.SEQUENCE,
            "sequence_file": "catchup_messages.md",
        },
    )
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
        profile_summary={"seq_event_type": "Happy Birthday", "seq_name": "Carol Jones"},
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
    assert deal.profile_summary["seq_msg_index"] == 1
    assert "seq_started_at" in deal.profile_summary

@pytest.mark.django_db
def test_drop_catchup_connect_tasks_only_removes_catchup():
    catchup, _ = Campaign.objects.get_or_create(
        name=CATCHUP_CAMPAIGN_NAME,
        defaults={"kind": Campaign.Kind.SEQUENCE},
    )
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

    deleted = scheduler.drop_sequence_connect_tasks([catchup, regular])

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


@pytest.mark.django_db
def test_reconcile_reseeds_a_lost_catchup_send(fake_session):
    """A PENDING draft whose send task failed must not sit there forever."""
    draft = DraftedCatchUp.objects.create(
        profile_url="https://www.linkedin.com/in/orphan/",
        name="Orphan Olly",
        event_type="Happy Birthday",
        draft_text="Happy birthday!",
    )

    scheduler.reconcile(fake_session)

    assert Task.objects.filter(
        task_type=Task.TaskType.SEND_CATCHUP,
        status=Task.Status.PENDING,
        payload__draft_id=draft.pk,
    ).exists()