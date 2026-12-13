# tests/test_sequence_campaign.py
"""Sequence campaigns: import, pacing, intro send, deterministic follow-ups."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from crm.models import Deal, Lead
from linkedin.enums import ProfileState
from linkedin.models import ActionLog, Campaign, Task
from linkedin.setup.followers import create_sequence_deals, parse_contacts
from linkedin.tasks import scheduler
from linkedin.tasks.intro import handle_send_intro
from linkedin.tasks.sequence import (
    SEQUENCE_INTERVALS,
    get_sequence_messages,
    handle_sequence_follow_up,
    render_message,
)
from linkedin.exceptions import SequenceTemplateError


@pytest.fixture(autouse=True)
def _reset_anchor():
    scheduler._connect_window_anchor = None
    yield
    scheduler._connect_window_anchor = None


@pytest.fixture
def sequence_campaign(db, fake_session):
    campaign = Campaign.objects.create(
        name="Follower Nudge",
        kind=Campaign.Kind.SEQUENCE,
        sequence_file="follower_messages.md",
        send_window=Campaign.SendWindow.MESSAGE_HOUR,
    )
    campaign.users.add(fake_session.django_user)
    fake_session.campaign = campaign
    # Open the message window so intro/follow-up tests can send immediately.
    scheduler.set_connect_window_anchor(timezone.now() - timedelta(hours=3.5))
    return campaign


def _deal(campaign, public_id="jane", state=ProfileState.READY_TO_MESSAGE, **summary):
    lead = Lead.objects.create(
        public_identifier=public_id,
        linkedin_url=f"https://www.linkedin.com/in/{public_id}/",
        urn=f"urn:li:member:{abs(hash(public_id)) % 10**6}:{public_id}",
    )
    return Deal.objects.create(
        lead=lead,
        campaign=campaign,
        state=state,
        profile_summary=summary or None,
    )


def _task(campaign, task_type=Task.TaskType.SEND_INTRO, **payload):
    task = Task.objects.create(
        task_type=task_type,
        payload={"campaign_id": campaign.pk, **payload},
        scheduled_at=timezone.now(),
    )
    task.mark_running()
    return task


# ── Parsing / rendering ──


def test_parse_contacts_accepts_url_name_and_name_url():
    text = """
    https://www.linkedin.com/in/jane-doe/
    John Smith, https://www.linkedin.com/in/john-smith/
    Ada | https://www.linkedin.com/in/ada/
    not a url
    https://www.linkedin.com/in/jane-doe/
    """
    assert parse_contacts(text) == [
        ("jane-doe", ""),
        ("john-smith", "John Smith"),
        ("ada", "Ada"),
    ]


def test_parse_contacts_ignores_duplicates():
    text = "https://www.linkedin.com/in/a/\nA, https://www.linkedin.com/in/a/"
    assert parse_contacts(text) == [("a", "")]


def test_sequence_messages_come_from_campaign_file(sequence_campaign):
    messages = get_sequence_messages(sequence_campaign)
    assert len(messages) == 5
    assert "following along" in messages[0].lower()


def test_render_message_substitutes_name_and_link():
    assert render_message("Hey [Name]", name="Jane Doe") == "Hey Jane Doe"
    assert render_message(
        "See [Link]", name="Jane", link="https://x.test",
    ) == "See https://x.test"


def test_render_message_uses_there_and_rejects_missing_link():
    assert render_message("Hey [Name]", name="") == "Hey there"
    assert render_message("See [Link]", name="Jane", link="") == ""


def test_render_message_rejects_unresolved_placeholder():
    with pytest.raises(SequenceTemplateError):
        render_message("a gap in [insert common problem]", name="Jane")


# ── Import ──


@pytest.mark.django_db
def test_create_sequence_deals_creates_ready_to_message(sequence_campaign):
    counts = create_sequence_deals(
        sequence_campaign,
        [("jane-doe", "Jane Doe"), ("john", "")],
    )
    assert counts == {"created": 2, "existing": 0, "engaged": 0}
    assert Deal.objects.filter(
        campaign=sequence_campaign, state=ProfileState.READY_TO_MESSAGE,
    ).count() == 2
    assert Deal.objects.get(lead__public_identifier="jane-doe").profile_summary == {
        "seq_name": "Jane Doe",
    }


@pytest.mark.django_db
def test_create_sequence_deals_is_idempotent(sequence_campaign):
    contacts = [("jane-doe", "Jane Doe")]
    create_sequence_deals(sequence_campaign, contacts)
    counts = create_sequence_deals(sequence_campaign, contacts)
    assert counts["created"] == 0
    assert counts["existing"] == 1


@pytest.mark.django_db
def test_create_sequence_deals_skips_engaged_elsewhere(sequence_campaign):
    other, _ = Campaign.objects.get_or_create(name="Other")
    lead = Lead.objects.create(
        public_identifier="jane-doe",
        linkedin_url="https://www.linkedin.com/in/jane-doe/",
    )
    Deal.objects.create(lead=lead, campaign=other, state=ProfileState.CONNECTED)

    counts = create_sequence_deals(sequence_campaign, [("jane-doe", "")])

    assert counts == {"created": 0, "existing": 0, "engaged": 1}
    assert not Deal.objects.filter(campaign=sequence_campaign).exists()


# ── Intro pump ──


@pytest.mark.django_db
def test_intro_sends_first_message_and_starts_follow_up(
    sequence_campaign, fake_session,
):
    deal = _deal(sequence_campaign, "jane-doe", seq_name="Jane Doe")
    task = _task(sequence_campaign)

    with patch("linkedin.actions.message.send_raw_message", return_value=True) as send:
        handle_send_intro(task, fake_session, {})

    assert send.call_count == 1
    assert "following along" in send.call_args.args[2].lower()
    deal.refresh_from_db()
    assert deal.state == ProfileState.CONNECTED
    assert deal.profile_summary["seq_msg_index"] == 0
    assert "seq_started_at" in deal.profile_summary
    assert ActionLog.objects.filter(
        action_type=ActionLog.ActionType.FOLLOW_UP,
    ).count() == 1
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="jane-doe",
        status=Task.Status.PENDING,
    ).exists()


@pytest.mark.django_db
def test_intro_paces_the_next_pump(sequence_campaign, fake_session):
    _deal(sequence_campaign, "jane-doe")
    task = _task(sequence_campaign)

    with patch("linkedin.actions.message.send_raw_message", return_value=True):
        handle_send_intro(task, fake_session, {})

    assert Task.objects.filter(
        task_type=Task.TaskType.SEND_INTRO,
        status=Task.Status.PENDING,
    ).count() == 1


@pytest.mark.django_db
def test_intro_gives_up_after_three_failures(sequence_campaign, fake_session):
    deal = _deal(sequence_campaign, "jane-doe")

    with patch("linkedin.actions.message.send_raw_message", return_value=False):
        for _ in range(3):
            Task.objects.filter(task_type=Task.TaskType.SEND_INTRO).delete()
            handle_send_intro(_task(sequence_campaign), fake_session, {})

    deal.refresh_from_db()
    assert deal.state == ProfileState.FAILED
    assert "messageable" in deal.reason


# ── Follow-up engine ──


@pytest.mark.django_db
def test_sequence_follow_up_sends_due_nudge(sequence_campaign, fake_session):
    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_name="Jane Doe", seq_started_at=started.isoformat(), seq_msg_index=0,
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    assert send.call_count == 1
    deal.refresh_from_db()
    assert deal.profile_summary["seq_msg_index"] == 1
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="jane-doe",
        status=Task.Status.PENDING,
    ).exists()


@pytest.mark.django_db
def test_sequence_ignores_replies_from_before_it_started(sequence_campaign, fake_session):
    from chat.models import ChatMessage
    from django.contrib.contenttypes.models import ContentType

    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_started_at=started.isoformat(), seq_msg_index=0,
    )
    ChatMessage.objects.create(
        content_type=ContentType.objects.get_for_model(Lead),
        object_id=deal.lead_id,
        content="Reply from months ago",
        linkedin_urn="urn:li:msg:old-reply-1",
        is_outgoing=False,
        creation_date=started - timedelta(days=90),
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    assert send.call_count == 1
    deal.refresh_from_db()
    assert deal.state == ProfileState.CONNECTED
    assert deal.profile_summary["seq_msg_index"] == 1


@pytest.mark.django_db
def test_sequence_follow_up_waits_until_due(sequence_campaign, fake_session):
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_started_at=timezone.now().isoformat(), seq_msg_index=0,
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    send.assert_not_called()
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        status=Task.Status.PENDING,
    ).exists()


@pytest.mark.django_db
def test_sequence_reply_hands_off_to_agent(sequence_campaign, fake_session):
    from chat.models import ChatMessage
    from django.contrib.contenttypes.models import ContentType

    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_started_at=started.isoformat(), seq_msg_index=0,
    )
    ChatMessage.objects.create(
        content_type=ContentType.objects.get_for_model(Lead),
        object_id=deal.lead_id,
        content="Thanks!",
        linkedin_urn="urn:li:msg:reply-1",
        is_outgoing=False,
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    send.assert_not_called()
    deal.refresh_from_db()
    assert deal.state == ProfileState.CONNECTED
    assert deal.profile_summary["seq_handoff_at"]
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="jane-doe",
        status=Task.Status.PENDING,
    ).exists()


@pytest.mark.django_db
def test_unknown_event_type_closes_without_nudges(sequence_campaign, fake_session):
    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_started_at=started.isoformat(), seq_msg_index=0,
        seq_event_type="Catch Up",
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    send.assert_not_called()
    deal.refresh_from_db()
    assert deal.state == ProfileState.COMPLETED
    assert deal.reason == "No sequence for event type"


@pytest.mark.django_db
def test_unknown_event_type_falls_back_to_the_generic_section():
    campaign = Campaign.objects.create(
        name="Catch Up",
        kind=Campaign.Kind.SEQUENCE,
        sequence_file="catchup_messages.md",
    )
    messages = get_sequence_messages(campaign, "Catch Up Event")
    assert messages
    assert messages[0].startswith("Hey [Name], quick context")


@pytest.mark.django_db
def test_handed_off_thread_runs_the_agent(
    sequence_campaign, fake_session,
):
    from types import SimpleNamespace

    from chat.models import ChatMessage
    from django.contrib.contenttypes.models import ContentType
    from linkedin.tasks.follow_up import handle_follow_up

    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_started_at=started.isoformat(), seq_msg_index=1,
        seq_handoff_at=timezone.now().isoformat(),
    )
    ChatMessage.objects.create(
        content_type=ContentType.objects.get_for_model(Lead),
        object_id=deal.lead_id,
        content="What assessment?",
        linkedin_urn="urn:li:msg:reply-2",
        is_outgoing=False,
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")
    decision = SimpleNamespace(
        action="wait", message=None, outcome=None, follow_up_hours=24,
        finance_opt_out=False,
    )

    with patch(
        "linkedin.agents.follow_up.run_follow_up_agent", return_value=decision,
    ) as agent, patch(
        "linkedin.db.summaries.materialize_profile_summary_if_missing",
    ), patch(
        "linkedin.actions.message.send_raw_message",
    ) as send:
        handle_follow_up(task, fake_session, {})

    agent.assert_called_once()
    send.assert_not_called()
    assert Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        payload__public_id="jane-doe",
        status=Task.Status.PENDING,
    ).exists()


# ── Scheduler wiring ──


@pytest.mark.django_db
def test_ready_to_message_enqueues_one_pump_per_campaign(sequence_campaign):
    from linkedin.tasks.scheduler import on_deal_state_entered

    deal_a = _deal(sequence_campaign, "a")
    deal_b = _deal(sequence_campaign, "b")
    on_deal_state_entered(deal_a)
    on_deal_state_entered(deal_b)

    assert Task.objects.filter(
        task_type=Task.TaskType.SEND_INTRO,
        status=Task.Status.PENDING,
        payload__campaign_id=sequence_campaign.pk,
    ).count() == 1


@pytest.mark.django_db
def test_reconcile_seeds_pump_and_no_connect_for_sequence(
    sequence_campaign, fake_session,
):
    _deal(sequence_campaign, "jane-doe")
    scheduler.reconcile(fake_session)

    assert Task.objects.filter(
        task_type=Task.TaskType.SEND_INTRO,
        status=Task.Status.PENDING,
    ).exists()
    assert not Task.objects.filter(
        task_type=Task.TaskType.CONNECT,
        payload__campaign_id=sequence_campaign.pk,
    ).exists()


# ── Quotas and schedule ──


@pytest.mark.django_db
def test_campaign_daily_limit_caps_actions(sequence_campaign, fake_session):
    sequence_campaign.daily_message_limit = 2
    sequence_campaign.save(update_fields=["daily_message_limit"])
    profile = fake_session.linkedin_profile
    profile.follow_up_daily_limit = 10
    profile.save(update_fields=["follow_up_daily_limit"])

    for _ in range(2):
        profile.record_action(ActionLog.ActionType.FOLLOW_UP, sequence_campaign)

    assert not profile.can_execute(
        ActionLog.ActionType.FOLLOW_UP, campaign=sequence_campaign,
    )
    assert profile.remaining_quota(
        ActionLog.ActionType.FOLLOW_UP, campaign=sequence_campaign,
    ) == 0
    # The account-wide budget still has room for other campaigns.
    assert profile.can_execute(ActionLog.ActionType.FOLLOW_UP)


def test_message_window_opens_three_hours_after_anchor():
    anchor = timezone.now().replace(microsecond=0)
    scheduler.set_connect_window_anchor(anchor)

    assert scheduler.seconds_until_message_window(now=anchor) == pytest.approx(
        3 * 3600, abs=1,
    )
    mid = anchor + timedelta(hours=3, minutes=30)
    assert scheduler.seconds_until_message_window(now=mid) == 0
    after = anchor + timedelta(hours=4, minutes=1)
    assert scheduler.seconds_until_message_window(now=after) == pytest.approx(
        23 * 3600 - 60, abs=2,
    )


def test_message_delay_splits_the_hour():
    anchor = timezone.now().replace(microsecond=0)
    scheduler.set_connect_window_anchor(anchor)
    delay = scheduler.message_delay_seconds(30, now=anchor + timedelta(hours=3))
    assert 102 <= delay <= 120  # 3600s / 30, downward jitter


def test_catchup_spacing_compresses_the_batch():
    anchor = timezone.now().replace(microsecond=0)
    scheduler.set_connect_window_anchor(anchor)
    now = anchor + timedelta(hours=2, minutes=10)
    # The batch is capped at CATCHUP_SEND_MAX_INTERVAL_SECONDS so catchups
    # finish before the connect window opens.
    assert scheduler.catchup_send_interval_seconds(10, now=now) == 180
    # A 100-card batch cannot fit the 45-minute batch cap; it falls back to
    # the one-minute floor.
    assert scheduler.catchup_send_interval_seconds(100, now=now) == 60


@pytest.mark.django_db
def test_follow_up_is_dropped_for_a_closed_deal(sequence_campaign, fake_session):
    """A task can outlive its Deal — a completed sequence must not be messaged."""
    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.COMPLETED,
        seq_started_at=started.isoformat(), seq_msg_index=0,
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    send.assert_not_called()
    assert not Task.objects.filter(
        task_type=Task.TaskType.FOLLOW_UP,
        status=Task.Status.PENDING,
    ).exists()


@pytest.mark.django_db
def test_batched_follow_up_waits_for_message_window(
    sequence_campaign, fake_session,
):
    scheduler.set_connect_window_anchor(timezone.now())
    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_started_at=started.isoformat(), seq_msg_index=0,
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    send.assert_not_called()
    pending = Task.objects.get(
        task_type=Task.TaskType.FOLLOW_UP,
        status=Task.Status.PENDING,
    )
    assert pending.scheduled_at > timezone.now() + timedelta(hours=2)


@pytest.mark.django_db
def test_next_step_keeps_its_calendar_day_after_a_late_send(
    sequence_campaign, fake_session,
):
    """A nudge sent a day late must not push the rest of the sequence out."""
    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_started_at=started.isoformat(), seq_msg_index=0,
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    assert send.called
    pending = Task.objects.get(
        task_type=Task.TaskType.FOLLOW_UP,
        status=Task.Status.PENDING,
        payload__public_id="jane-doe",
    )
    # The day-2 nudge went out on day 3; the day-6 step is still due on day 6.
    expected = started + timedelta(days=SEQUENCE_INTERVALS[2])
    assert abs((pending.scheduled_at - expected).total_seconds()) < 120


@pytest.mark.django_db
def test_follow_up_sends_when_todays_message_window_has_closed(
    sequence_campaign, fake_session,
):
    """Waiting for tomorrow's window would move the step a calendar day."""
    scheduler.set_connect_window_anchor(timezone.now() - timedelta(hours=5))
    started = timezone.now() - timedelta(days=3)
    deal = _deal(
        sequence_campaign, "jane-doe", state=ProfileState.CONNECTED,
        seq_started_at=started.isoformat(), seq_msg_index=0,
    )
    task = _task(sequence_campaign, Task.TaskType.FOLLOW_UP, public_id="jane-doe")

    with patch("linkedin.db.chat.sync_conversation", return_value=[]), patch(
        "linkedin.actions.message.send_raw_message", return_value=True,
    ) as send:
        handle_sequence_follow_up(task, fake_session, deal)

    assert send.called