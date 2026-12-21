import csv
import io
from datetime import timedelta
from unittest.mock import patch

import numpy as np
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from crm.models import Deal, Lead, Outcome
from linkedin.actions.followers import _parse_reported_total
from linkedin.actions.message import send_raw_message
from linkedin.db.deals import get_ready_to_connect_profiles, set_profile_state
from linkedin.db.leads import get_leads_for_qualification, merge_leads
from linkedin.enums import ProfileState
from linkedin.models import DraftedCatchUp, Task
from linkedin.tasks.catchup import handle_send_catchup
from linkedin.unfollow import (
    enforce_unfollowed,
    extract_member_id,
    is_unfollowed_no_contact,
    mark_unfollowed,
    reconcile_followers,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("urn:li:fsd_profile:ACoAAA6PploB6b3M1KEzrMew3AP9ug4z3UmdddE", "ACoAAA6PploB6b3M1KEzrMew3AP9ug4z3UmdddE"),
        ("https://www.linkedin.com/in/ACoAAA6PploB6b3M1KEzrMew3AP9ug4z3UmdddE/", "ACoAAA6PploB6b3M1KEzrMew3AP9ug4z3UmdddE"),
        ("https://www.linkedin.com/in/Jane-Doe/", "jane-doe"),
        ("urn:li:member:12345", "12345"),
        ("", ""),
    ],
)
def test_extract_member_id(raw, expected):
    assert extract_member_id(raw) == expected


def test_parse_reported_total():
    assert _parse_reported_total("2,016 followers") == 2016
    assert _parse_reported_total("1 follower") == 1
    assert _parse_reported_total("No count here") is None


@pytest.mark.django_db
def test_set_profile_state_stamps_connected_at_once(fake_session):
    lead = Lead.objects.create(
        public_identifier="alice",
        linkedin_url="https://www.linkedin.com/in/alice/",
    )
    Deal.objects.create(lead=lead, campaign=fake_session.campaign, state=ProfileState.PENDING)

    set_profile_state(fake_session, "alice", ProfileState.CONNECTED.value)
    lead.refresh_from_db()
    first = lead.connected_at
    assert first is not None

    earlier = first - timedelta(days=5)
    Lead.objects.filter(pk=lead.pk).update(connected_at=earlier)
    set_profile_state(fake_session, "alice", ProfileState.CONNECTED.value)
    lead.refresh_from_db()
    assert lead.connected_at == earlier


@pytest.mark.django_db
def test_mark_unfollowed_closes_active_deals_and_blocks_send(fake_session):
    lead = Lead.objects.create(
        public_identifier="bob",
        linkedin_url="https://www.linkedin.com/in/bob/",
        urn="urn:li:fsd_profile:ACoAABBBBBBBBBBBBBBBBBBBBBBBBBBBBB",
        connected_at=timezone.now(),
        embedding=np.zeros(384, dtype=np.float32).tobytes(),
    )
    deal = Deal.objects.create(
        lead=lead,
        campaign=fake_session.campaign,
        state=ProfileState.CONNECTED,
    )

    assert is_unfollowed_no_contact("bob") is False
    assert mark_unfollowed(lead, reason="Missing from scan") is True
    assert mark_unfollowed(lead, reason="Duplicate") is False
    assert is_unfollowed_no_contact("bob") is True
    assert enforce_unfollowed(lead) is True

    deal.refresh_from_db()
    assert deal.state == ProfileState.COMPLETED
    assert deal.outcome == Outcome.UNFOLLOWED

    # Excluded from send_raw_message without touching the browser.
    assert send_raw_message(fake_session, {"public_identifier": "bob"}, "hi") is False
    # Excluded from qualification and ready pools.
    assert get_leads_for_qualification(fake_session) == []
    assert get_ready_to_connect_profiles(fake_session) == []
    # Excluded from GP training set.
    X, y = Lead.get_labeled_arrays(fake_session.campaign)
    assert len(X) == 0 and len(y) == 0


@pytest.mark.django_db
def test_reconcile_followers_safety_gates_and_urn_matching(fake_session):
    kept = Lead.objects.create(
        public_identifier="kept-user",
        linkedin_url="https://www.linkedin.com/in/kept-user/",
        urn="urn:li:fsd_profile:ACoAAKEPT0000000000000000000000000",
        connected_at=timezone.now(),
    )
    gone = Lead.objects.create(
        public_identifier="gone-user",
        linkedin_url="https://www.linkedin.com/in/gone-user/",
        urn="urn:li:fsd_profile:ACoAAGONE0000000000000000000000000",
        connected_at=timezone.now(),
    )
    no_urn = Lead.objects.create(
        public_identifier="no-urn-user",
        linkedin_url="https://www.linkedin.com/in/no-urn-user/",
        connected_at=timezone.now(),
    )
    Deal.objects.create(lead=gone, campaign=fake_session.campaign, state=ProfileState.CONNECTED)

    with pytest.raises(ValueError, match="empty"):
        reconcile_followers([])

    with pytest.raises(ValueError, match="Incomplete"):
        reconcile_followers(
            ["https://www.linkedin.com/in/ACoAAKEPT0000000000000000000000000/"],
            reported_total=100,
        )

    # Dry-run flags nobody and skips leads missing a URN on encrypted-only scans.
    dry = reconcile_followers(
        ["https://www.linkedin.com/in/ACoAAKEPT0000000000000000000000000/"],
        reported_total=1,
        apply=False,
    )
    assert dry["still_following"] == 1
    assert dry["skipped_no_urn"] == 1
    assert [l.public_identifier for l in dry["missing"]] == ["gone-user"]
    assert dry["flagged"] == 0
    gone.refresh_from_db()
    assert gone.unfollowed_no_contact is False

    # Apply flags only gone-user; kept-user and no-urn-user stay untouched.
    applied = reconcile_followers(
        ["https://www.linkedin.com/in/ACoAAKEPT0000000000000000000000000/"],
        reported_total=1,
        apply=True,
    )
    assert applied["flagged"] == 1
    kept.refresh_from_db()
    gone.refresh_from_db()
    no_urn.refresh_from_db()
    assert kept.unfollowed_no_contact is False
    assert gone.unfollowed_no_contact is True
    assert no_urn.unfollowed_no_contact is False


@pytest.mark.django_db
def test_catchup_sends_greeting_only_to_unfollowed_lead(fake_session):
    Lead.objects.create(
        public_identifier="carol",
        linkedin_url="https://www.linkedin.com/in/carol/",
        unfollowed_no_contact=True,
        unfollowed_at=timezone.now(),
        unfollowed_reason="test",
    )
    draft = DraftedCatchUp.objects.create(
        profile_url="https://www.linkedin.com/in/carol/",
        name="Carol",
        event_type="Happy Birthday",
        draft_text="Happy birthday!",
    )
    task = Task.objects.create(
        task_type=Task.TaskType.SEND_CATCHUP,
        payload={"draft_id": draft.pk},
        scheduled_at=timezone.now(),
    )
    task.mark_running()

    with patch("linkedin.actions.catchup.send_catchup_message") as mock_send:
        handle_send_catchup(task, fake_session, {})

    mock_send.assert_called_once()
    sent_text = mock_send.call_args.args[2]
    assert sent_text.startswith("Happy birthday!")
    assert "pass my name along" in sent_text
    assert "15-question" not in sent_text
    draft.refresh_from_db()
    assert draft.status == DraftedCatchUp.Status.SENT
    assert Deal.objects.filter(lead__public_identifier="carol").count() == 0


@pytest.mark.django_db
def test_merge_leads_preserves_connected_and_unfollowed():
    t1 = timezone.now() - timedelta(days=10)
    t2 = timezone.now() - timedelta(days=2)
    keep = Lead.objects.create(
        public_identifier="keep-slug",
        linkedin_url="https://www.linkedin.com/in/keep-slug/",
        connected_at=t2,
    )
    drop = Lead.objects.create(
        public_identifier="drop-slug",
        linkedin_url="https://www.linkedin.com/in/drop-slug/",
        urn="urn:li:fsd_profile:ACoAAMERGE000000000000000000000000",
        connected_at=t1,
        unfollowed_no_contact=True,
        unfollowed_at=t2,
        unfollowed_reason="missing",
    )

    merge_leads(keep=keep, drop=drop)
    keep.refresh_from_db()
    assert keep.connected_at == t1
    assert keep.unfollowed_no_contact is True
    assert keep.unfollowed_at == t2
    assert keep.unfollowed_reason == "missing"


@pytest.mark.django_db
def test_sync_followers_command_dry_run_apply_and_export(tmp_path):
    Lead.objects.create(
        public_identifier="stay",
        linkedin_url="https://www.linkedin.com/in/stay/",
        urn="urn:li:fsd_profile:ACoAASTAY0000000000000000000000000",
        connected_at=timezone.now(),
    )
    gone = Lead.objects.create(
        public_identifier="left",
        linkedin_url="https://www.linkedin.com/in/left/",
        urn="urn:li:fsd_profile:ACoAALEFT0000000000000000000000000",
        connected_at=timezone.now(),
    )
    scan_file = tmp_path / "followers.txt"
    scan_file.write_text(
        "https://www.linkedin.com/in/ACoAASTAY0000000000000000000000000/\n",
        encoding="utf-8",
    )
    export_csv = tmp_path / "connections.csv"

    with pytest.raises(CommandError, match="Incomplete"):
        call_command(
            "sync_followers",
            file=str(scan_file),
            reported_total=50,
            stdout=io.StringIO(),
        )

    out = io.StringIO()
    call_command(
        "sync_followers",
        file=str(scan_file),
        reported_total=1,
        stdout=out,
    )
    assert "DRY-RUN" in out.getvalue()
    gone.refresh_from_db()
    assert gone.unfollowed_no_contact is False

    out = io.StringIO()
    call_command(
        "sync_followers",
        file=str(scan_file),
        reported_total=1,
        apply=True,
        export=str(export_csv),
        stdout=out,
    )
    assert "APPLIED" in out.getvalue()
    gone.refresh_from_db()
    assert gone.unfollowed_no_contact is True

    with export_csv.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert {r["public_identifier"]: r["unfollowed_no_contact"] for r in rows} == {
        "stay": "False",
        "left": "True",
    }
