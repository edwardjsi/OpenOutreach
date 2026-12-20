"""Tests for merging duplicate Lead rows that share a LinkedIn URN."""
from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from chat.models import ChatMessage
from crm.models import Deal, Lead
from linkedin.db.leads import merge_leads
from linkedin.enums import ProfileState
from linkedin.models import Campaign, Task

SHARED_URN = "urn:li:fsd_profile:SHARED"


def _lead(public_identifier, urn=None, **kwargs):
    return Lead.objects.create(
        public_identifier=public_identifier,
        linkedin_url=f"https://www.linkedin.com/in/{public_identifier}/",
        urn=urn,
        **kwargs,
    )


def _campaign(name="Catch Up"):
    campaign, _ = Campaign.objects.get_or_create(
        name=name,
        defaults={"kind": Campaign.Kind.SEQUENCE},
    )
    return campaign


def _task(campaign, public_id, task_type=Task.TaskType.FOLLOW_UP):
    return Task.objects.create(
        task_type=task_type,
        payload={"campaign_id": campaign.pk, "public_id": public_id},
        scheduled_at=timezone.now(),
    )


@pytest.mark.django_db
class TestMergeLeads:
    def test_moves_deals_urn_chat_messages_and_tasks(self):
        owner = _lead("alice-canonical", urn=SHARED_URN)
        duplicate = _lead("alice")
        campaign = _campaign()

        deal = Deal.objects.create(
            lead=duplicate,
            campaign=campaign,
            state=ProfileState.CONNECTED.value,
        )
        message = ChatMessage.objects.create(
            content_type=ContentType.objects.get_for_model(Lead),
            object_id=owner.pk,
            content="hi",
            linkedin_urn="urn:li:msg:1",
        )
        owner_task = _task(campaign, "alice-canonical")

        merge_leads(keep=duplicate, drop=owner)

        duplicate.refresh_from_db()
        assert duplicate.urn == SHARED_URN
        assert not Lead.objects.filter(pk=owner.pk).exists()
        deal.refresh_from_db()
        assert deal.lead_id == duplicate.pk
        message.refresh_from_db()
        assert message.object_id == duplicate.pk
        owner_task.refresh_from_db()
        assert owner_task.payload["public_id"] == "alice"

    def test_merges_flags_and_embedding(self):
        owner = _lead(
            "alice-canonical",
            urn=SHARED_URN,
            embedding=b"emb",
            disqualified=True,
            finance_opt_out=True,
            finance_opt_out_at=timezone.now(),
            finance_opt_out_reason="no thanks",
        )
        duplicate = _lead("alice")

        merge_leads(keep=duplicate, drop=owner)

        duplicate.refresh_from_db()
        assert duplicate.embedding == b"emb"
        assert duplicate.disqualified is True
        assert duplicate.finance_opt_out is True
        assert duplicate.finance_opt_out_reason == "no thanks"

    def test_rejects_different_urns(self):
        a = _lead("alice", urn=SHARED_URN)
        b = _lead("bob", urn="urn:li:fsd_profile:OTHER")

        with pytest.raises(ValueError):
            merge_leads(keep=a, drop=b)

        assert Lead.objects.filter(pk=b.pk).exists()

    def test_conflicting_campaign_deal_keeps_more_advanced(self):
        owner = _lead("alice-canonical", urn=SHARED_URN)
        duplicate = _lead("alice")
        campaign = _campaign()

        keep_deal = Deal.objects.create(
            lead=duplicate,
            campaign=campaign,
            state=ProfileState.CONNECTED.value,
        )
        drop_deal = Deal.objects.create(
            lead=owner,
            campaign=campaign,
            state=ProfileState.PENDING.value,
        )

        merge_leads(keep=duplicate, drop=owner)

        assert not Deal.objects.filter(pk=drop_deal.pk).exists()
        keep_deal.refresh_from_db()
        assert keep_deal.lead_id == duplicate.pk

    def test_conflicting_campaign_deal_swaps_when_drop_is_ahead(self):
        owner = _lead("alice-canonical", urn=SHARED_URN)
        duplicate = _lead("alice")
        campaign = _campaign()

        keep_deal = Deal.objects.create(
            lead=duplicate,
            campaign=campaign,
            state=ProfileState.PENDING.value,
        )
        drop_deal = Deal.objects.create(
            lead=owner,
            campaign=campaign,
            state=ProfileState.CONNECTED.value,
        )

        merge_leads(keep=duplicate, drop=owner)

        assert not Deal.objects.filter(pk=keep_deal.pk).exists()
        drop_deal.refresh_from_db()
        assert drop_deal.lead_id == duplicate.pk

    def test_repointed_task_deduped_against_survivors_task(self):
        owner = _lead("alice-canonical", urn=SHARED_URN)
        duplicate = _lead("alice")
        campaign = _campaign()

        keep_task = _task(campaign, "alice")
        owner_task = _task(campaign, "alice-canonical")

        merge_leads(keep=duplicate, drop=owner)

        assert Task.objects.filter(pk=keep_task.pk).exists()
        assert not Task.objects.filter(pk=owner_task.pk).exists()


@pytest.mark.django_db
class TestGetProfileMerge:
    def test_get_urn_merges_colliding_owner_into_lead(self, fake_session):
        owner = _lead("alice-canonical", urn=SHARED_URN)
        duplicate = _lead("alice")
        campaign = fake_session.campaign
        deal = Deal.objects.create(
            lead=duplicate,
            campaign=campaign,
            state=ProfileState.CONNECTED.value,
        )

        with patch("linkedin.api.client.PlaywrightLinkedinAPI") as MockAPI:
            MockAPI.return_value.get_profile.return_value = (
                {"urn": SHARED_URN, "first_name": "Alice"},
                {},
            )
            assert duplicate.get_urn(fake_session) == SHARED_URN

        duplicate.refresh_from_db()
        assert duplicate.urn == SHARED_URN
        assert not Lead.objects.filter(pk=owner.pk).exists()
        deal.refresh_from_db()
        assert deal.lead_id == duplicate.pk

    def test_existing_different_urn_is_not_merged(self, fake_session):
        owner = _lead("alice-canonical", urn=SHARED_URN)
        lead = _lead("alice", urn="urn:li:fsd_profile:OLD")

        with patch("linkedin.api.client.PlaywrightLinkedinAPI") as MockAPI:
            MockAPI.return_value.get_profile.return_value = (
                {"urn": SHARED_URN},
                {},
            )
            lead.get_profile(fake_session)

        assert Lead.objects.filter(pk=owner.pk).exists()
        lead.refresh_from_db()
        assert lead.urn == "urn:li:fsd_profile:OLD"


@pytest.mark.django_db
class TestDedupeLeadsCommand:
    def test_dry_run_then_apply(self, fake_session):
        from django.core.management import call_command

        owner = _lead("alice-canonical", urn=SHARED_URN)
        duplicate = _lead("alice")
        campaign = fake_session.campaign
        Deal.objects.create(
            lead=duplicate,
            campaign=campaign,
            state=ProfileState.CONNECTED.value,
        )

        with patch(
            "linkedin.browser.registry.resolve_profile",
            return_value=fake_session.linkedin_profile,
        ), patch(
            "linkedin.browser.registry.get_or_create_session",
            return_value=fake_session,
        ), patch("linkedin.api.client.PlaywrightLinkedinAPI") as MockAPI:
            MockAPI.return_value.get_profile.return_value = (
                {"urn": SHARED_URN},
                {},
            )
            out = StringIO()
            call_command("dedupe_leads", "--dry-run", stdout=out)
            assert "would merge" in out.getvalue()
            assert Lead.objects.filter(pk=owner.pk).exists()

            call_command("dedupe_leads", stdout=StringIO())

        assert not Lead.objects.filter(pk=owner.pk).exists()
        duplicate.refresh_from_db()
        assert duplicate.urn == SHARED_URN

    def test_caches_missing_urn_when_no_collision(self, fake_session):
        from django.core.management import call_command

        lead = _lead("bob")

        with patch(
            "linkedin.browser.registry.resolve_profile",
            return_value=fake_session.linkedin_profile,
        ), patch(
            "linkedin.browser.registry.get_or_create_session",
            return_value=fake_session,
        ), patch("linkedin.api.client.PlaywrightLinkedinAPI") as MockAPI:
            MockAPI.return_value.get_profile.return_value = (
                {"urn": SHARED_URN},
                {},
            )
            call_command("dedupe_leads", stdout=StringIO())

        lead.refresh_from_db()
        assert lead.urn == SHARED_URN
