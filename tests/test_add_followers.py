import io

import pytest
from django.core.management import call_command

from crm.models import Deal
from linkedin.enums import ProfileState
from linkedin.models import Campaign, Task


@pytest.mark.django_db
def test_add_followers_creates_batched_campaign(fake_session, tmp_path):
    path = tmp_path / "followers.txt"
    path.write_text(
        "Jane Doe, https://www.linkedin.com/in/jane-doe/\n"
        "https://www.linkedin.com/in/john/\n",
        encoding="utf-8",
    )

    call_command(
        "add_followers",
        campaign="Follower Nudge",
        file=str(path),
        stdout=io.StringIO(),
    )

    campaign = Campaign.objects.get(name="Follower Nudge")
    assert campaign.kind == Campaign.Kind.SEQUENCE
    assert campaign.send_window == Campaign.SendWindow.MESSAGE_HOUR
    assert campaign.daily_message_limit == 30
    assert campaign.sequence_file == "follower_messages.md"
    assert Deal.objects.filter(
        campaign=campaign, state=ProfileState.READY_TO_MESSAGE,
    ).count() == 2
    assert Task.objects.filter(
        task_type=Task.TaskType.SEND_INTRO,
        status=Task.Status.PENDING,
        payload__campaign_id=campaign.pk,
    ).count() == 1
