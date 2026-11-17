"""Mark Catch Up as a sequence campaign and rename its summary keys."""
from django.db import migrations


CATCHUP_CAMPAIGN_NAME = "Catch Up"
CATCHUP_SEQUENCE_FILE = "catchup_messages.md"


def _rename_keys(summary: dict) -> dict:
    renamed = dict(summary)
    for old, new in (
        ("catchup_sent_at", "seq_started_at"),
        ("catchup_msg_index", "seq_msg_index"),
        ("event_type", "seq_event_type"),
        ("name", "seq_name"),
    ):
        if old in renamed:
            renamed[new] = renamed.pop(old)
    return renamed


def forwards(apps, schema_editor):
    Campaign = apps.get_model("linkedin", "Campaign")
    Deal = apps.get_model("crm", "Deal")

    Campaign.objects.filter(name=CATCHUP_CAMPAIGN_NAME).update(
        kind="sequence",
        sequence_file=CATCHUP_SEQUENCE_FILE,
    )

    campaign = Campaign.objects.filter(name=CATCHUP_CAMPAIGN_NAME).first()
    if campaign is None:
        return
    for deal in Deal.objects.filter(campaign=campaign).exclude(profile_summary=None):
        deal.profile_summary = _rename_keys(deal.profile_summary)
        deal.save(update_fields=["profile_summary"])


def backwards(apps, schema_editor):
    Campaign = apps.get_model("linkedin", "Campaign")
    Deal = apps.get_model("crm", "Deal")

    campaign = Campaign.objects.filter(name=CATCHUP_CAMPAIGN_NAME).first()
    if campaign is not None:
        campaign.kind = "discovery"
        campaign.sequence_file = ""
        campaign.save(update_fields=["kind", "sequence_file"])
        for deal in Deal.objects.filter(campaign=campaign).exclude(profile_summary=None):
            renamed = {}
            for key, value in (deal.profile_summary or {}).items():
                renamed[{
                    "seq_started_at": "catchup_sent_at",
                    "seq_msg_index": "catchup_msg_index",
                    "seq_event_type": "event_type",
                    "seq_name": "name",
                }.get(key, key)] = value
            deal.profile_summary = renamed
            deal.save(update_fields=["profile_summary"])


class Migration(migrations.Migration):

    dependencies = [
        ("linkedin", "0011_campaign_kind_sequence_file"),
        ("crm", "0010_deal_state_ready_to_message"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]