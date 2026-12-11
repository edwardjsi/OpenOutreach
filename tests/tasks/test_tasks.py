# tests/tasks/test_tasks.py
import pytest
from datetime import timedelta
from unittest.mock import patch, MagicMock

from django.utils import timezone

from crm.models import Deal
from linkedin.agents.follow_up import FollowUpDecision
from linkedin.db.deals import set_profile_state
from linkedin.db.leads import create_enriched_lead, promote_lead_to_deal
from linkedin.models import ActionLog, Task
from linkedin.ml.qualifier import BayesianQualifier
from linkedin.enums import ProfileState
from linkedin.exceptions import ProfileInaccessibleError, ReachedConnectionLimit, SkipProfile
from linkedin.tasks.connect import ConnectStrategy, handle_connect
from linkedin.tasks.check_pending import handle_check_pending
from linkedin.tasks.follow_up import handle_follow_up


SAMPLE_PROFILE = {
    "first_name": "Alice",
    "last_name": "Smith",
    "headline": "Engineer",
    "positions": [{"company_name": "Acme"}],
}


def _mock_strategy(candidate, qualifier=None):
    """Build a ConnectStrategy that returns a fixed candidate."""
    return ConnectStrategy(
        find_candidate=lambda s: candidate,
        qualifier=qualifier or MagicMock(explain=lambda *a, **kw: ""),
    )


def _assert_deal_state(session, public_id, expected_state: ProfileState):
    from crm.models import Deal
    deal = Deal.objects.get(
        lead__linkedin_url=f"https://www.linkedin.com/in/{public_id}/",
        campaign=session.campaign,
    )
    assert deal.state == expected_state


def _make_qualified(session, public_id="alice"):
    url = f"https://www.linkedin.com/in/{public_id}/"
    create_enriched_lead(session, url, SAMPLE_PROFILE)
    promote_lead_to_deal(session, public_id)


def _make_pending(session, public_id="alice"):
    _make_qualified(session, public_id)
    set_profile_state(session, public_id, ProfileState.PENDING.value)
    # set_profile_state's scheduler hook auto-enqueues a check_pending task.
    # Tests construct their own Task rows via _make_task, so wipe the fixture task.
    Task.objects.all().delete()


def _make_connected(session, public_id="alice"):
    _make_qualified(session, public_id)
    set_profile_state(session, public_id, ProfileState.CONNECTED.value)
    Task.objects.all().delete()


def _make_old_deal(session, days):
    from crm.models import Deal
    deal = Deal.objects.filter(campaign=session.campaign).first()
    Deal.objects.filter(pk=deal.pk).update(
        update_date=timezone.now() - timedelta(days=days)
    )


def _make_task(task_type, payload, **kwargs):
    """Create a task and mark it RUNNING (matching daemon behavior)."""
    return Task.objects.create(
        task_type=task_type,
        status=Task.Status.RUNNING,
        scheduled_at=kwargs.pop("scheduled_at", timezone.now()),
        started_at=timezone.now(),
        payload=payload,
        **kwargs,
    )


def _build_context(fake_session):
    """Build qualifiers dict for task handlers."""
    qualifier = BayesianQualifier(seed=42)
    qualifier.rank_profiles = lambda profiles, **kw: profiles
    return {fake_session.campaign.pk: qualifier}


# ── handle_connect tests ────────────────────────────────────────


@pytest.mark.django_db
class TestHandleConnect:
    @pytest.fixture(autouse=True)
    def _db(self, db):
        pass

    def _candidate(self):
        return {"public_identifier": "alice", "url": "https://www.linkedin.com/in/alice/", "profile": SAMPLE_PROFILE}

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.search.visit_profile")
    @patch("linkedin.actions.connect.send_connection_request")
    @patch("linkedin.actions.status.get_connection_status")
    def test_sends_connection_and_records(self, mock_status, mock_send, mock_visit, mock_strategy, fake_session):
        _make_qualified(fake_session)
        Deal.objects.filter(
            lead__public_identifier="alice", campaign=fake_session.campaign,
        ).update(connect_retry_after=timezone.now() + timedelta(hours=1))
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.return_value = ProfileState.QUALIFIED
        mock_send.return_value = ProfileState.PENDING

        task = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        qualifiers = _build_context(fake_session)
        handle_connect(task, fake_session, qualifiers)

        _assert_deal_state(fake_session, "alice", ProfileState.PENDING)
        assert ActionLog.objects.filter(action_type=ActionLog.ActionType.CONNECT).count() == 1
        deal = Deal.objects.get(lead__public_identifier="alice", campaign=fake_session.campaign)
        assert deal.connect_retry_after is None

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.connect.send_connection_request")
    @patch("linkedin.actions.status.get_connection_status")
    def test_playwright_failure_parks_lead_and_pauses(self, mock_status, mock_send, mock_strategy, fake_session):
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        from linkedin.conf import CONNECT_UI_FAILURE_PAUSE_SECONDS

        _make_qualified(fake_session)
        set_profile_state(fake_session, "alice", ProfileState.READY_TO_CONNECT.value)
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.return_value = ProfileState.QUALIFIED
        mock_send.side_effect = PlaywrightTimeoutError("send selector never matched")

        task = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        qualifiers = _build_context(fake_session)
        handle_connect(task, fake_session, qualifiers)

        deal = Deal.objects.get(lead__public_identifier="alice", campaign=fake_session.campaign)
        assert deal.state == ProfileState.READY_TO_CONNECT
        assert deal.connect_retry_after is not None
        assert deal.connect_retry_after > timezone.now()

        next_task = Task.objects.filter(
            task_type=Task.TaskType.CONNECT,
            status=Task.Status.PENDING,
            payload__campaign_id=fake_session.campaign.pk,
        ).exclude(pk=task.pk).first()
        assert next_task is not None
        assert next_task.scheduled_at >= timezone.now() + timedelta(
            seconds=CONNECT_UI_FAILURE_PAUSE_SECONDS - 5,
        )

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.connect.send_connection_request")
    @patch("linkedin.actions.status.get_connection_status")
    def test_two_ui_failures_disable_connects_for_today(
        self, mock_status, mock_send, mock_strategy, fake_session,
    ):
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        _make_qualified(fake_session)
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.return_value = ProfileState.QUALIFIED
        mock_send.side_effect = PlaywrightTimeoutError("selector broke")

        qualifiers = _build_context(fake_session)

        first = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        handle_connect(first, fake_session, qualifiers)
        first.mark_completed()

        # Emulate the daemon claiming the retry scheduled by the first failure.
        retry = Task.objects.get(
            task_type=Task.TaskType.CONNECT, status=Task.Status.PENDING,
        )
        retry.mark_running()
        handle_connect(retry, fake_session, qualifiers)

        profile = fake_session.linkedin_profile
        assert profile._connect_ui_failures == 2
        assert ActionLog.ActionType.CONNECT in profile._exhausted

        next_connect = Task.objects.get(
            task_type=Task.TaskType.CONNECT, status=Task.Status.PENDING,
        )
        assert next_connect.scheduled_at >= timezone.now() + timedelta(hours=20)

        # Once tripped, later tasks must not touch the browser at all.
        Task.objects.filter(
            task_type=Task.TaskType.CONNECT, status=Task.Status.PENDING,
        ).delete()
        blocked = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        handle_connect(blocked, fake_session, qualifiers)

        assert mock_send.call_count == 2
        assert mock_status.call_count == 2
        next_connect = Task.objects.get(
            task_type=Task.TaskType.CONNECT, status=Task.Status.PENDING,
        )
        assert next_connect.scheduled_at >= timezone.now() + timedelta(hours=20)

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.connect.send_connection_request")
    @patch("linkedin.actions.status.get_connection_status")
    def test_success_resets_ui_failure_streak(self, mock_status, mock_send, mock_strategy, fake_session):
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        _make_qualified(fake_session)
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.return_value = ProfileState.QUALIFIED
        mock_send.side_effect = PlaywrightTimeoutError("selector broke")

        qualifiers = _build_context(fake_session)
        first = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        handle_connect(first, fake_session, qualifiers)
        assert fake_session.linkedin_profile._connect_ui_failures == 1

        mock_send.side_effect = None
        mock_send.return_value = ProfileState.PENDING
        second = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        handle_connect(second, fake_session, qualifiers)

        assert fake_session.linkedin_profile._connect_ui_failures == 0

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.search.visit_profile")
    @patch("linkedin.actions.connect.send_connection_request")
    @patch("linkedin.actions.status.get_connection_status")
    def test_enqueues_check_pending_after_connect(self, mock_status, mock_send, mock_visit, mock_strategy, fake_session):
        _make_qualified(fake_session)
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.return_value = ProfileState.QUALIFIED
        mock_send.return_value = ProfileState.PENDING

        task = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        qualifiers = _build_context(fake_session)
        handle_connect(task, fake_session, qualifiers)

        assert Task.objects.filter(
            task_type=Task.TaskType.CHECK_PENDING,
            status=Task.Status.PENDING,
            payload__public_id="alice",
        ).exists()

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.status.get_connection_status")
    def test_marks_preexisting_connected(self, mock_status, mock_strategy, fake_session):
        _make_qualified(fake_session)
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.return_value = ProfileState.CONNECTED

        task = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        qualifiers = _build_context(fake_session)
        handle_connect(task, fake_session, qualifiers)

        _assert_deal_state(fake_session, "alice", ProfileState.CONNECTED)
        # Should enqueue follow_up for already-connected profile
        assert Task.objects.filter(
            task_type=Task.TaskType.FOLLOW_UP,
            status=Task.Status.PENDING,
            payload__public_id="alice",
        ).exists()

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.status.get_connection_status")
    def test_handles_rate_limit(self, mock_status, mock_strategy, fake_session):
        _make_qualified(fake_session)
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.side_effect = ReachedConnectionLimit("weekly limit")

        task = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        qualifiers = _build_context(fake_session)
        handle_connect(task, fake_session, qualifiers)

        assert ActionLog.ActionType.CONNECT in fake_session.linkedin_profile._exhausted

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.search.visit_profile")
    @patch("linkedin.actions.connect.send_connection_request")
    @patch("linkedin.actions.status.get_connection_status")
    def test_handles_skip_profile(self, mock_status, mock_send, mock_visit, mock_strategy, fake_session):
        _make_qualified(fake_session)
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.return_value = ProfileState.QUALIFIED
        mock_send.side_effect = SkipProfile("bad profile")

        task = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        qualifiers = _build_context(fake_session)
        handle_connect(task, fake_session, qualifiers)

        _assert_deal_state(fake_session, "alice", ProfileState.FAILED)

    @patch("linkedin.tasks.connect.strategy_for")
    def test_reschedules_when_no_candidate(self, mock_strategy, fake_session):
        mock_strategy.return_value = _mock_strategy(None)

        task = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        qualifiers = _build_context(fake_session)
        handle_connect(task, fake_session, qualifiers)

        # Should enqueue another connect with longer delay
        next_task = Task.objects.filter(
            task_type=Task.TaskType.CONNECT,
            status=Task.Status.PENDING,
            payload__campaign_id=fake_session.campaign.pk,
        ).exclude(pk=task.pk).first()
        assert next_task is not None

    @patch("linkedin.tasks.connect.strategy_for")
    @patch("linkedin.actions.search.visit_profile")
    @patch("linkedin.actions.connect.send_connection_request")
    @patch("linkedin.actions.status.get_connection_status")
    def test_self_reschedules_connect(self, mock_status, mock_send, mock_visit, mock_strategy, fake_session):
        _make_qualified(fake_session)
        mock_strategy.return_value = _mock_strategy(self._candidate())
        mock_status.return_value = ProfileState.QUALIFIED
        mock_send.return_value = ProfileState.PENDING

        task = _make_task(Task.TaskType.CONNECT, {"campaign_id": fake_session.campaign.pk})
        qualifiers = _build_context(fake_session)
        handle_connect(task, fake_session, qualifiers)

        # Should have enqueued next connect task
        next_connect = Task.objects.filter(
            task_type=Task.TaskType.CONNECT,
            status=Task.Status.PENDING,
            payload__campaign_id=fake_session.campaign.pk,
        ).exclude(pk=task.pk).first()
        assert next_connect is not None


# ── handle_check_pending tests ──────────────────────────────────────


@pytest.mark.django_db
class TestHandleCheckPending:
    @pytest.fixture(autouse=True)
    def _db(self, db):
        pass

    @patch("linkedin.actions.status.get_connection_status")
    def test_transitions_to_connected(self, mock_status, fake_session):
        mock_status.return_value = ProfileState.CONNECTED
        _make_pending(fake_session)

        task = _make_task(
            Task.TaskType.CHECK_PENDING,
            {"campaign_id": fake_session.campaign.pk, "public_id": "alice", "backoff_hours": 24},
        )
        qualifiers = _build_context(fake_session)
        handle_check_pending(task, fake_session, qualifiers)

        _assert_deal_state(fake_session, "alice", ProfileState.CONNECTED)
        # Should enqueue follow_up
        assert Task.objects.filter(
            task_type=Task.TaskType.FOLLOW_UP,
            payload__public_id="alice",
        ).exists()

    @patch("linkedin.actions.status.get_connection_status")
    def test_stays_pending_and_doubles_backoff(self, mock_status, fake_session):
        import json
        mock_status.return_value = ProfileState.PENDING
        _make_pending(fake_session)

        task = _make_task(
            Task.TaskType.CHECK_PENDING,
            {"campaign_id": fake_session.campaign.pk, "public_id": "alice", "backoff_hours": 72},
        )
        qualifiers = _build_context(fake_session)
        handle_check_pending(task, fake_session, qualifiers)

        _assert_deal_state(fake_session, "alice", ProfileState.PENDING)

        # Deal should have doubled backoff
        from crm.models import Deal
        from linkedin.url_utils import public_id_to_url
        deal = Deal.objects.get(lead__linkedin_url=public_id_to_url("alice"))
        assert deal.backoff_hours == 144

        # Should have re-enqueued check_pending with new backoff
        next_task = Task.objects.filter(
            task_type=Task.TaskType.CHECK_PENDING,
            status=Task.Status.PENDING,
            payload__public_id="alice",
        ).exclude(pk=task.pk).first()
        assert next_task is not None
        assert next_task.payload["backoff_hours"] == 144

    @patch("linkedin.actions.status.get_connection_status")
    def test_noop_when_deal_missing(self, mock_status, fake_session):
        task = _make_task(
            Task.TaskType.CHECK_PENDING,
            {"campaign_id": fake_session.campaign.pk, "public_id": "nonexistent", "backoff_hours": 24},
        )
        qualifiers = _build_context(fake_session)
        handle_check_pending(task, fake_session, qualifiers)
        mock_status.assert_not_called()

    @patch("linkedin.actions.status.get_connection_status")
    def test_inaccessible_profile_marks_failed(self, mock_status, fake_session):
        mock_status.side_effect = ProfileInaccessibleError("alice (HTTP 404)")
        _make_pending(fake_session)

        task = _make_task(
            Task.TaskType.CHECK_PENDING,
            {"campaign_id": fake_session.campaign.pk, "public_id": "alice", "backoff_hours": 24},
        )
        qualifiers = _build_context(fake_session)
        handle_check_pending(task, fake_session, qualifiers)

        _assert_deal_state(fake_session, "alice", ProfileState.FAILED)

        from crm.models import Deal
        from linkedin.url_utils import public_id_to_url
        deal = Deal.objects.get(lead__linkedin_url=public_id_to_url("alice"))
        assert "Profile inaccessible" in deal.reason

        # FAILED has no implied task — nothing may re-seed the probe.
        assert not Task.objects.filter(
            task_type=Task.TaskType.CHECK_PENDING,
            status=Task.Status.PENDING,
            payload__public_id="alice",
        ).exclude(pk=task.pk).exists()


# ── handle_follow_up tests ─────────────────────────────────────


@pytest.mark.django_db
class TestHandleFollowUp:
    @patch("linkedin.db.summaries.materialize_profile_summary_if_missing")
    @patch("linkedin.actions.message.send_raw_message", return_value=True)
    @patch("linkedin.agents.follow_up.run_follow_up_agent")
    def test_send_message_records_action_and_enqueues(self, mock_agent, mock_send, mock_materialize, fake_session):
        mock_agent.return_value = FollowUpDecision(
            action="send_message", message="Hello Alice!", follow_up_hours=72,
        )
        _make_connected(fake_session)

        task = _make_task(
            Task.TaskType.FOLLOW_UP,
            {"campaign_id": fake_session.campaign.pk, "public_id": "alice"},
        )
        qualifiers = _build_context(fake_session)
        handle_follow_up(task, fake_session, qualifiers)

        # Lazy profile_summary materialization runs once with the right Deal.
        mock_materialize.assert_called_once()
        materialized_deal = mock_materialize.call_args[0][0]
        assert materialized_deal.lead.public_identifier == "alice"
        assert materialized_deal.campaign_id == fake_session.campaign.pk

        # Agent is called with the Deal (new signature), not a profile dict.
        mock_agent.assert_called_once()
        agent_deal = mock_agent.call_args[0][1]
        assert agent_deal.lead.public_identifier == "alice"

        mock_send.assert_called_once()
        assert ActionLog.objects.filter(action_type=ActionLog.ActionType.FOLLOW_UP).count() == 1
        assert Task.objects.filter(task_type=Task.TaskType.FOLLOW_UP, status=Task.Status.PENDING).exists()

    @patch("linkedin.db.summaries.materialize_profile_summary_if_missing")
    @patch("linkedin.actions.message.send_raw_message", return_value=False)
    @patch("linkedin.agents.follow_up.run_follow_up_agent")
    def test_send_failure_resets_to_connected_and_reenqueues(self, mock_agent, mock_send, mock_materialize, fake_session):
        mock_agent.return_value = FollowUpDecision(
            action="send_message", message="Hi!", follow_up_hours=24,
        )
        _make_connected(fake_session)

        task = _make_task(
            Task.TaskType.FOLLOW_UP,
            {"campaign_id": fake_session.campaign.pk, "public_id": "alice"},
        )
        qualifiers = _build_context(fake_session)
        handle_follow_up(task, fake_session, qualifiers)

        assert ActionLog.objects.filter(action_type=ActionLog.ActionType.FOLLOW_UP).count() == 0
        deal = Deal.objects.get(lead__public_identifier="alice", campaign=fake_session.campaign)
        assert deal.state == ProfileState.QUALIFIED

    @patch("linkedin.db.summaries.materialize_profile_summary_if_missing")
    @patch("linkedin.agents.follow_up.run_follow_up_agent")
    def test_mark_completed_sets_state(self, mock_agent, mock_materialize, fake_session):
        mock_agent.return_value = FollowUpDecision(
            action="mark_completed", outcome="unresponsive", follow_up_hours=0,
        )
        _make_connected(fake_session)

        task = _make_task(
            Task.TaskType.FOLLOW_UP,
            {"campaign_id": fake_session.campaign.pk, "public_id": "alice"},
        )
        qualifiers = _build_context(fake_session)
        handle_follow_up(task, fake_session, qualifiers)

        assert ActionLog.objects.filter(action_type=ActionLog.ActionType.FOLLOW_UP).count() == 0
        deal = Deal.objects.get(lead__public_identifier="alice", campaign=fake_session.campaign)
        assert deal.state == ProfileState.COMPLETED
        assert not Task.objects.filter(task_type=Task.TaskType.FOLLOW_UP, status=Task.Status.PENDING).exists()

    @patch("linkedin.db.summaries.materialize_profile_summary_if_missing")
    @patch("linkedin.agents.follow_up.run_follow_up_agent")
    def test_wait_enqueues_follow_up(self, mock_agent, mock_materialize, fake_session):
        mock_agent.return_value = FollowUpDecision(
            action="wait", follow_up_hours=48,
        )
        _make_connected(fake_session)

        task = _make_task(
            Task.TaskType.FOLLOW_UP,
            {"campaign_id": fake_session.campaign.pk, "public_id": "alice"},
        )
        qualifiers = _build_context(fake_session)
        handle_follow_up(task, fake_session, qualifiers)

        assert ActionLog.objects.filter(action_type=ActionLog.ActionType.FOLLOW_UP).count() == 0
        assert Task.objects.filter(task_type=Task.TaskType.FOLLOW_UP, status=Task.Status.PENDING).exists()

    @patch("linkedin.agents.follow_up.run_follow_up_agent")
    def test_noop_when_deal_missing(self, mock_agent, fake_session):
        task = _make_task(
            Task.TaskType.FOLLOW_UP,
            {"campaign_id": fake_session.campaign.pk, "public_id": "nonexistent"},
        )
        qualifiers = _build_context(fake_session)
        handle_follow_up(task, fake_session, qualifiers)
        mock_agent.assert_not_called()

    def test_reschedules_on_rate_limit(self, fake_session):
        _make_connected(fake_session)
        fake_session.linkedin_profile.follow_up_daily_limit = 0
        fake_session.linkedin_profile.save(update_fields=["follow_up_daily_limit"])

        task = _make_task(
            Task.TaskType.FOLLOW_UP,
            {"campaign_id": fake_session.campaign.pk, "public_id": "alice"},
        )
        qualifiers = _build_context(fake_session)
        handle_follow_up(task, fake_session, qualifiers)

        # Should have re-enqueued with delay
        next_task = Task.objects.filter(
            task_type=Task.TaskType.FOLLOW_UP,
            status=Task.Status.PENDING,
            payload__public_id="alice",
        ).exclude(pk=task.pk).first()
        assert next_task is not None