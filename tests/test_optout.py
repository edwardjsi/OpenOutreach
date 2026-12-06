# tests/test_optout.py
"""Permanent finance opt-out: detection, persistence, and send guards."""
from io import StringIO
from types import SimpleNamespace

import pytest

from crm.models import Deal, Lead, Outcome
from linkedin.enums import ProfileState
from linkedin.optout import (
    enforce_finance_optout,
    is_finance_optout,
    is_finance_opted_out,
    mark_finance_optout,
)


SAMPLE_PROFILE = {
    "first_name": "Alice",
    "last_name": "Smith",
    "headline": "Engineer",
    "positions": [{"company_name": "Acme"}],
}


POSITIVES = [
    "I appreciate your concern, but I prefer to keep my financial planning private. "
    "I'm not looking to discuss my personal income or financial situation. "
    "Thank you for understanding.",
    "Sorry i was not looking for any financial planning now",
    "Sir i am not doing any financial planning right now",
    "Sir, I am not looking for any financial advice now. thank you",
    "I prefer to keep my personal financial matters private. Thank you for "
    "understanding. Let's keep our conversation general rather than discussing my personal",
    "Please stop messaging me about money",
    "I don't want any financial advice",
    "No more finance talk please",
    "Unsubscribe",
    "I already have a financial advisor, thanks.",
    "I already work with a financial planner.",
    "My finances are taken care of, I don't need any help.",
    "My financial planning is sorted, thanks.",
    "I have someone who handles my investments.",
    "I don't need any help, thank you.",
    "No need for financial advice, thanks.",
    "I'm all set financially.",
]

NEGATIVES = [
    "When I encounter a complex production issue, I try to stay methodical and focus "
    "on understanding the actual impact before jumping to conclusions.",
    "What has worked best for me is treating cost as an engineering concern, not just "
    "a finance one.",
    "I review my financial plans whenever needed, but I prefer to keep things simple "
    "and focus on my financial goals rather than overthinking every detail.",
    "I'm not sure which career I should switch to.",
    "I feel like going abroad and making more money and improving quality of my life.",
    "Sometimes I think about my financial future, but I try not to worry too much.",
    "I have a financial question about the product.",
    "I don't need a call right now, but email works.",
    "My team handles the finances for the project.",
    "I'm all set for the meeting.",
]


@pytest.mark.parametrize("text", POSITIVES)
def test_detects_explicit_refusals(text):
    assert is_finance_optout(text)


@pytest.mark.parametrize("text", NEGATIVES)
def test_ignores_non_refusals(text):
    assert not is_finance_optout(text)


def _make_lead(session, public_id="alice"):
    from linkedin.db.leads import create_enriched_lead

    url = f"https://www.linkedin.com/in/{public_id}/"
    create_enriched_lead(session, url, SAMPLE_PROFILE)
    return Lead.objects.get(public_identifier=public_id)


def _qualified_deal(session, public_id="alice"):
    from linkedin.db.leads import promote_lead_to_deal

    lead = _make_lead(session, public_id)
    deal = promote_lead_to_deal(session, public_id)
    return lead, deal


@pytest.mark.django_db
class TestMarkFinanceOptout:
    def test_marks_lead_and_closes_deal(self, fake_session):
        lead, deal = _qualified_deal(fake_session)

        assert mark_finance_optout(
            lead,
            reason="test",
            evidence="not looking for financial advice",
            source="test",
        )

        lead.refresh_from_db()
        deal.refresh_from_db()
        assert lead.finance_opt_out is True
        assert lead.finance_opt_out_at is not None
        assert lead.finance_opt_out_reason == "test"
        assert deal.state == ProfileState.COMPLETED
        assert deal.outcome == Outcome.OPTED_OUT

    def test_idempotent(self, fake_session):
        lead, _deal = _qualified_deal(fake_session)
        assert mark_finance_optout(lead) is True
        assert mark_finance_optout(lead) is False

    def test_is_opted_out_lookup(self, fake_session):
        lead, _deal = _qualified_deal(fake_session)
        assert is_finance_opted_out(lead.public_identifier) is False
        mark_finance_optout(lead)
        assert is_finance_opted_out(lead.public_identifier) is True

    def test_completed_deal_is_relabelled(self, fake_session):
        lead, deal = _qualified_deal(fake_session)
        deal.state = ProfileState.COMPLETED
        deal.outcome = Outcome.UNRESPONSIVE
        deal.save(update_fields=["state", "outcome"])

        mark_finance_optout(lead)

        deal.refresh_from_db()
        assert deal.state == ProfileState.COMPLETED
        assert deal.outcome == Outcome.OPTED_OUT

    def test_failed_deal_keeps_its_label(self, fake_session):
        lead, deal = _qualified_deal(fake_session)
        deal.state = ProfileState.FAILED
        deal.outcome = Outcome.WRONG_FIT
        deal.save(update_fields=["state", "outcome"])

        mark_finance_optout(lead)

        deal.refresh_from_db()
        assert deal.state == ProfileState.FAILED
        assert deal.outcome == Outcome.WRONG_FIT

    def test_enforce_closes_surviving_deal(self, fake_session):
        lead, deal = _qualified_deal(fake_session)
        lead.finance_opt_out = True
        lead.save(update_fields=["finance_opt_out"])

        assert enforce_finance_optout(lead) is True
        deal.refresh_from_db()
        assert deal.state == ProfileState.COMPLETED


@pytest.mark.django_db
def test_send_raw_message_refuses_opted_out_lead(fake_session):
    from linkedin.actions.message import send_raw_message

    lead, _deal = _qualified_deal(fake_session)
    mark_finance_optout(lead)

    sent = send_raw_message(
        fake_session,
        {"public_identifier": lead.public_identifier, "urn": "urn:li:fsd_profile:1"},
        "hello",
    )
    assert sent is False


@pytest.mark.django_db
def test_qualification_excludes_opted_out_lead(fake_session):
    from linkedin.db.leads import get_leads_for_qualification

    lead = _make_lead(fake_session, "bob")
    before = {p["public_identifier"] for p in get_leads_for_qualification(fake_session)}
    assert "bob" in before

    mark_finance_optout(lead)
    after = {p["public_identifier"] for p in get_leads_for_qualification(fake_session)}
    assert "bob" not in after


@pytest.mark.django_db
def test_ready_pool_excludes_opted_out_lead(fake_session):
    from linkedin.db.deals import get_qualified_profiles

    lead, _deal = _qualified_deal(fake_session)
    before = {p["public_identifier"] for p in get_qualified_profiles(fake_session)}
    assert "alice" in before

    mark_finance_optout(lead)
    after = {p["public_identifier"] for p in get_qualified_profiles(fake_session)}
    assert "alice" not in after


@pytest.mark.django_db
def test_gp_labels_skip_opted_out_deal(fake_session):
    _lead, deal = _qualified_deal(fake_session)
    deal.state = ProfileState.COMPLETED
    deal.outcome = Outcome.OPTED_OUT
    deal.save(update_fields=["state", "outcome"])

    _X, y = Lead.get_labeled_arrays(fake_session.campaign)
    assert len(y) == 0


@pytest.mark.django_db
def test_catchup_skips_opted_out_lead(fake_session):
    from linkedin.tasks.catchup import _should_skip

    lead = _make_lead(fake_session, "carol")
    Deal.objects.create(
        lead=lead,
        campaign=fake_session.campaign,
        state=ProfileState.FAILED,
    )
    assert _should_skip(lead.public_identifier) is False

    mark_finance_optout(lead)
    assert _should_skip(lead.public_identifier) is True


@pytest.mark.django_db
def test_chat_sync_hook_marks_optout(fake_session):
    from linkedin.db.chat import _maybe_mark_finance_optout

    lead = _make_lead(fake_session, "dave")
    message = SimpleNamespace(
        content="I'm not looking to discuss my personal income or financial situation.",
    )
    _maybe_mark_finance_optout(lead, message)

    lead.refresh_from_db()
    assert lead.finance_opt_out is True


@pytest.mark.django_db
def test_command_scan_and_apply(fake_session):
    from django.contrib.contenttypes.models import ContentType
    from django.core.management import call_command

    from chat.models import ChatMessage

    lead = _make_lead(fake_session, "erin")
    ct = ContentType.objects.get_for_model(Lead)
    ChatMessage.objects.create(
        content_type=ct,
        object_id=lead.pk,
        content="Please stop messaging me about money",
        is_outgoing=False,
        linkedin_urn="urn:test:erin:1",
    )

    out = StringIO()
    call_command("finance_optout", "--scan", stdout=out)
    assert "erin" in out.getvalue()

    call_command("finance_optout", "--apply", stdout=StringIO())
    lead.refresh_from_db()
    assert lead.finance_opt_out is True


@pytest.mark.django_db
def test_catchup_send_never_contacts_opted_out_lead(fake_session):
    """Opt-out wins even when the lead is engaged in another campaign."""
    from unittest.mock import patch

    from django.utils import timezone

    from linkedin.models import DraftedCatchUp, Task
    from linkedin.tasks.catchup import handle_send_catchup

    lead = _make_lead(fake_session, "frank")
    Deal.objects.create(
        lead=lead,
        campaign=fake_session.campaign,
        state=ProfileState.CONNECTED,
    )
    mark_finance_optout(lead)

    draft = DraftedCatchUp.objects.create(
        profile_url="https://www.linkedin.com/in/frank/",
        name="Frank",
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


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Best of luck in your finances!", True),
        ("best of luck with your finances.", True),
        ("Wishing you the best of luck in your finances, take care.", True),
        ("Best of luck with your new role!", False),
        ("Good luck with the finances.", False),
        ("Let me know if you have questions about your finances.", False),
    ],
)
def test_detects_optout_codeword(text, expected):
    from linkedin.optout import is_optout_codeword

    assert is_optout_codeword(text) is expected


@pytest.mark.django_db
def test_outgoing_codeword_marks_optout(fake_session):
    from types import SimpleNamespace

    from linkedin.db.chat import _maybe_mark_optout_codeword

    lead = _make_lead(fake_session, "heidi")
    _maybe_mark_optout_codeword(
        lead, SimpleNamespace(content="Best of luck in your finances!"),
    )

    lead.refresh_from_db()
    assert lead.finance_opt_out is True


@pytest.mark.django_db
def test_daily_sweep_applies_stored_optouts(fake_session):
    from django.contrib.contenttypes.models import ContentType

    from chat.models import ChatMessage
    from linkedin.optout import scan_messages_for_optouts

    ct = ContentType.objects.get_for_model(Lead)

    grace = _make_lead(fake_session, "grace")
    ChatMessage.objects.create(
        content_type=ct,
        object_id=grace.pk,
        content="My finances are taken care of, I don't need any help.",
        is_outgoing=False,
        linkedin_urn="urn:test:grace:1",
    )

    heidi = _make_lead(fake_session, "heidi")
    ChatMessage.objects.create(
        content_type=ct,
        object_id=heidi.pk,
        content="Best of luck in your finances!",
        is_outgoing=True,
        linkedin_urn="urn:test:heidi:1",
    )

    matched, applied = scan_messages_for_optouts(apply=True)
    assert matched == 2
    assert applied == 2

    grace.refresh_from_db()
    heidi.refresh_from_db()
    assert grace.finance_opt_out is True
    assert heidi.finance_opt_out is True

    # Second pass is idempotent — both leads are out of the candidate set.
    assert scan_messages_for_optouts(apply=True) == (0, 0)
